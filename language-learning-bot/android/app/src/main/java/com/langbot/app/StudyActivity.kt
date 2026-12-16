package com.langbot.app

import com.langbot.app.util.showAppIcon
import android.app.Dialog
import android.content.Intent
import android.graphics.Color
import android.graphics.Picture
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.PictureDrawable
import android.media.AudioAttributes
import android.media.MediaPlayer
import android.os.Bundle
import androidx.annotation.VisibleForTesting
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.Menu
import android.view.MenuItem
import android.text.SpannableString
import android.text.Spanned
import android.text.TextPaint
import android.text.method.LinkMovementMethod
import android.text.style.ClickableSpan
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.google.android.material.button.MaterialButton
import com.google.android.material.card.MaterialCardView
import com.langbot.app.util.correct
import com.langbot.app.util.mistakes
import com.langbot.app.databinding.ActivityStudyBinding
import com.langbot.app.network.BLSClient
import com.langbot.app.network.NetworkRetry
import com.langbot.app.network.Card
import com.langbot.app.network.CardButton
import com.langbot.app.network.PickOption
import com.langbot.app.network.RateRequest
import com.langbot.app.network.SessionResponse
import com.langbot.app.network.StartSessionRequest
import com.langbot.app.offline.AudioCache
import com.langbot.app.offline.BundleRefresh
import com.langbot.app.offline.OfflineCache
import com.langbot.app.offline.OfflineEngine
import com.langbot.app.offline.OfflineSemantics
import com.langbot.app.offline.OutboxSync
import com.langbot.app.offline.StoredBundle
import com.langbot.app.offline.SessionProgress
import com.langbot.app.prefs.UserPrefs
import kotlinx.coroutines.launch
import kotlinx.coroutines.Job

class StudyActivity : AppCompatActivity() {

    private lateinit var binding: ActivityStudyBinding
    private lateinit var userId: String
    private lateinit var languageId: String
    private var sessionId: String? = null

    // MediaPlayer instances for the current card's sounds
    private val players = mutableListOf<MediaPlayer>()

    // ── Звук: одна дорожка на экран ─────────────────────────────────────────
    // Варианты произношения играются цепочкой с паузой между ними. Без общего
    // владельца нажатие на другой вариант запускало вторую цепочку поверх
    // первой — а нажимают именно потому, что по первому звуку уже понятно, что
    // слово не то. Обрывать нужно и звук, и отложенный переход к следующему.
    private var playbackGen = 0
    private var activePlayer: MediaPlayer? = null
    private val playbackHandler = Handler(Looper.getMainLooper())
    // Отложенное «соединяемся…»: показывается, только если первая попытка
    // затянулась. См. showConnectionStatus.
    private val connectionHandler = Handler(Looper.getMainLooper())

    // Last pick-mode answer result: true=correct, false=wrong/dont_know, null=not a pick answer
    /**
     * Чем кончился ответ в пик-режиме.
     *
     * Состояния три, а не два. Раньше был Boolean, и «не знаю» попадало в
     * ту же корзину, что и промах: экран отвечал «✗ Неверно». Жалоба
     * владельца: «я выбираю пункт не знаю, на следующем экране статус
     * неправильно — нелогично, я честно признался, что не знаю». Признание
     * незнания и ошибка — разные вещи, и выглядеть должны по-разному.
     */
    private enum class PickOutcome { CORRECT, WRONG, DONT_KNOW }

    private var lastPickAnswerResult: PickOutcome? = null

    // ── Offline mode ──
    // Non-null while cached cards own navigation, including with a working connection.
    private var offline: OfflineEngine? = null
    // word_id of the currently rendered card — used to position the offline engine.
    private var lastWordId: String? = null
    // Guards against recording the current offline word's result more than once.
    private var offlineCurrentRecorded: Boolean = false
    // Локальная партия остаётся источником карточек и после восстановления связи.
    private var syncJob: Job? = null
    private var syncOnline = false
    private var syncFailed = false
    private var cardRenderGeneration = 0
    private var currentCard: Card? = null
    private var studyGeneration = 0
    // Результаты текущей локальной партии остаются в счётчиках после ACK.
    private val localRatings = linkedMapOf<String, String>()
    private var sessionProgress: SessionProgress? = null

    // Счётчики последней ОНЛАЙН-карточки — отсчёт для офлайна.
    //
    // Офлайн складывал свои ответы со счётчиками карточки из скачанной партии,
    // а они заморожены на времени скачивания — обычно нули. Поэтому в момент
    // пропажи связи «готово» падало с трёх на один, а полоска прогресса
    // откатывалась назад. Теперь офлайн продолжает с того места, на котором
    // человека застала пропажа.
    private var baseCorrect = 0
    private var baseWrong = 0
    private var baseHistory: List<String> = emptyList()
    /**
     * Слова, уже учтённые в отсчёте.
     *
     * После удачной отправки ответы уходят из очереди в отсчёт. Если то же
     * слово ответить ещё раз — а так и бывает после «ой, все-таки не знаю», —
     * оно посчиталось бы дважды, и счётчик сначала подскакивал, а потом падал
     * обратно, когда приходила правда с сервера.
     */
    private var baseWords: MutableSet<String> = mutableSetOf()
    // Засчитано ли текущее офлайновое слово знакомым: от этого зависит, какую
    // ответную сторону показывать — с «Ой, все-таки не знаю» или без.
    private var offlineScoredKnow: Boolean = false

    // Открытое окно увеличения карточки — закрывается вместе с экраном.
    @VisibleForTesting
    var cardZoomDialog: Dialog? = null
        private set

    // Последний запущенный звук примера для чтения — для проверок: сам звук в
    // них не играет, MediaPlayer там заглушка.
    @VisibleForTesting
    var lastSentenceSoundForTest: String? = null
        private set

    companion object {
        /**
         * Текст плашки офлайна. «Можно продолжать» — только когда на экране
         * есть карточка с кнопками. Владелец (06.12.2026): «при самом первом
         * открытии сессии экран слова ещё совсем пустой, но сообщение
         * подписано — можно нажимать; добавить проверку, что действительно
         * есть что нажимать».
         */
        fun offlineBannerText(pending: Int, syncFailed: Boolean, canAnswer: Boolean): String =
            if (syncFailed) "📴 Офлайн — результаты сохраняются локально ($pending) и отправятся при подключении"
            else "🔄 Результаты сохранены на телефоне ($pending). Синхронизация в фоне" +
                 if (canAnswer) " — можно продолжать." else "…"

        /** Сколько слов в офлайн-партии, если настройка не задана. */
        const val DEFAULT_BUNDLE_SIZE = 100

        /**
         * Размер офлайн-партии из настроек. Gson отдаёт числа как Double, а
         * настройка могла прийти строкой из старой записи.
         */
        fun bundleSizeOf(settings: Map<String, Any>?): Int {
            val raw = settings?.get("offline_bundle_size")
            val value = when (raw) {
                is Number -> raw.toInt()
                is String -> raw.toIntOrNull() ?: 0
                else -> 0
            }
            return if (value > 0) value else DEFAULT_BUNDLE_SIZE
        }

        private const val MENU_REFRESH = 1
        private const val MENU_STATS   = 2
        private const val MENU_RESTART = 3
        private const val MENU_ZOOM    = 4

        /** Сколько длится уменьшение при возврате (res/anim/zoom_exit.xml). */
        const val ZOOM_EXIT_MS = 420L

        /**
         * Сколько попыток делать на ответ по карточке.
         *
         * Человек ждёт прямо сейчас, а ответ всё равно ляжет в очередь и уйдёт
         * позже. Полная лесенка — двадцать три секунды под пальцем; на слабой
         * связи в метро это и выглядело как «нажал и ничего не происходит».
         */
        const val ANSWER_ATTEMPTS = 2

        /** Сколько длится разворачивание при входе (res/anim/zoom_enter.xml). */
        const val ZOOM_ENTER_MS = 480L

        /**
         * Через сколько сказать, что ждём ответа, на ПЕРВОЙ попытке.
         *
         * Полсекунды — граница, за которой человек перестаёт считать, что
         * нажатие сработало. Живой сервер отвечает за десятки миллисекунд и до
         * этой границы не доживает, поэтому на обычном нажатии плашка не
         * появляется вовсе.
         */
        const val FIRST_WAIT_NOTICE_MS = 500L

        /** Плашка связи не должна читаться как «подожди, не трогай». */
        const val ANSWER_WHILE_CONNECTING = "Можно отвечать, не дожидаясь"

        /** Пауза между голосами одного и того же слова. */
        const val BETWEEN_FILES_MS = 350L

        /** Пауза между разными вариантами ответа в пик-режиме. */
        const val BETWEEN_OPTIONS_MS = 800L

        /**
         * Сколько молчать перед следующим файлом.
         *
         * Внутри одного варианта пауза короткая — это одно и то же слово
         * разными голосами, и дробить его незачем. На границе вариантов
         * длиннее: под «▶ Все» они иначе сливаются в один поток, и сравнивать
         * становится нечего. Просьба владельца: «сделать чуть больше паузу
         * между разными строками».
         */
        @VisibleForTesting
        fun gapBefore(next: Int?, after: Int?): Long =
            if (next != after) BETWEEN_OPTIONS_MS else BETWEEN_FILES_MS

        /**
         * Рамка вокруг картинки, пока она разворачивается или сходится в точку.
         *
         * Просьба владельца: во время движения рамку видно, и понятно, что
         * уезжает целый лист, а не мигает экран. Пока картинку разглядывают,
         * рамка не нужна — снимается, когда движение закончилось.
         */
        fun framed(view: View, background: Int, density: Float) {
            val stroke = (3 * density + 0.5f).toInt()
            view.background = GradientDrawable().apply {
                setColor(background)
                setStroke(stroke, Color.parseColor("#222222"))
            }
        }

        /**
         * Обёртка для окна увеличения: рамка ложится по ВИДИМОЙ части экрана.
         *
         * Прежде рамка рисовалась прямо на картинке, растянутой во весь экран:
         * сверху её прятала строка состояния, а снизу оставалась широкая чёрная
         * полоса — место под навигацию. Обёртка с fitsSystemWindows отступает
         * от обеих полос, и рамка получается ровной со всех сторон.
         */
        fun zoomFrame(context: android.content.Context, content: View, background: Int): View {
            val box = android.widget.FrameLayout(context)
            box.fitsSystemWindows = true
            box.setBackgroundColor(background)
            // Полосы сверху и снизу — постоянные, а не на время движения.
            // Владелец (09.11.2026): «добавить какую-нибудь рамку сверху и
            // снизу — чтобы показать, что это увеличенный экран». Без них окно
            // увеличения ничем не отличалось от самой карточки, и по нему
            // пытались нажимать как по карточке.
            //
            // Картинка стоит МЕЖДУ полосами (отступы сверху и снизу), а не под
            // ними: иначе полоса закрывала бы заголовок, с которого увеличение
            // и начинается. Порядок детей держим: картинка — первая.
            val полоса = (ZOOM_BAR_DP * context.resources.displayMetrics.density + 0.5f).toInt()
            box.addView(content, android.widget.FrameLayout.LayoutParams(
                android.widget.FrameLayout.LayoutParams.MATCH_PARENT,
                android.widget.FrameLayout.LayoutParams.MATCH_PARENT).apply {
                    topMargin = полоса
                    bottomMargin = полоса
                })
            box.addView(zoomBar(context, "🔍 Увеличение", полоса),
                android.widget.FrameLayout.LayoutParams(
                    android.widget.FrameLayout.LayoutParams.MATCH_PARENT, полоса, Gravity.TOP))
            box.addView(zoomBar(context, "«назад» — вернуться к карточке", полоса),
                android.widget.FrameLayout.LayoutParams(
                    android.widget.FrameLayout.LayoutParams.MATCH_PARENT, полоса, Gravity.BOTTOM))
            return box
        }

        /** Высота полос окна увеличения. */
        const val ZOOM_BAR_DP = 26

        /** Метка кнопок звука, которые нажимаются и в окне увеличения. */
        const val SOUND_CELL_TAG = "zoom-sound-cell"

        /** Цвет полос — цвет панели приложения: видно, что это часть программы. */
        const val ZOOM_BAR_COLOR = "#1565C0"

        private fun zoomBar(context: android.content.Context, text: String, height: Int): TextView {
            val tv = TextView(context)
            tv.text = text
            tv.textSize = 12f
            tv.setTextColor(Color.WHITE)
            tv.gravity = Gravity.CENTER
            tv.setBackgroundColor(Color.parseColor(ZOOM_BAR_COLOR))
            tv.minHeight = height
            return tv
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityStudyBinding.inflate(layoutInflater)
        setContentView(binding.root)
        // Технические сообщения через пару секунд сворачиваются в значок в углу.
        com.langbot.app.util.TechNotice.collapsing(this)

        userId = UserPrefs.getUserId(this) ?: run { finish(); return }
        languageId = intent.getStringExtra("language_id") ?: run { finish(); return }
        val langName = intent.getStringExtra("language_name") ?: "Учёба"

        setSupportActionBar(binding.toolbar)
        showAppIcon()
        supportActionBar?.title = langName
        supportActionBar?.setDisplayHomeAsUpEnabled(true)
        binding.toolbar.setNavigationOnClickListener { finish() }

        binding.swipeRefresh.setOnRefreshListener { refresh() }

        // Запасные ссылки отдельной строкой: нужны, только если в тексте
        // плашки не нашлось слов, на которые ссылку вешать. См. showNotice.
        listOf(binding.linkRestartNow, binding.linkRestartStale).forEach { link ->
            link.paintFlags = link.paintFlags or android.graphics.Paint.UNDERLINE_TEXT_FLAG
            link.setOnClickListener { confirmRestart() }
        }

        OfflineCache.init(this)  // defensive — normally done in LangBotApp
        AudioCache.init(this)

        loadSession()
    }

    override fun onDestroy() {
        super.onDestroy()
        releasePlayers()
        cardZoomDialog?.dismiss()
        cardZoomDialog = null
    }

    /**
     * Карточка целиком на весь экран, с увеличением пальцами.
     *
     * Увеличивать нужно не только графики: огласовки в таблицах — мелкие знаки
     * под буквами, и в обычном кегле их не разглядеть. Снимаем рисунок уже
     * собранного столбца карточки: в нём те же таблицы, подсветки и направление
     * письма, и при увеличении текст перерисовывается буквами, а не
     * растягивается пикселями, как было бы со снимком картинкой.
     *
     * Рисунок — все блоки экстра инфо, включая то, что ниже края экрана:
     * увеличение не должно обрываться там, где кончилась видимая часть. Кнопок
     * ответа в нём нет: нарисованные, они выглядели настоящими, и по ним
     * пытались нажимать.
     *
     * @param from блок, по которому нажали: с него и открываем. null — от начала
     *             карточки (пункт меню «Увеличить»).
     */
    private fun openCardZoom(from: View?) {
        // Второе нажатие, пока первое окно ещё открыто, не открывает второе.
        //
        // Жалоба владельца: «если нажать быстро 2 раза — открываются 2
        // увеличенных картинки». Нажатие приходит и на блок карточки, и на
        // пункт меню, а поле cardZoomDialog помнит только последнее окно:
        // первое оставалось висеть под вторым, и закрыть его было нечем —
        // возврат убирал верхнее, а под ним оказывалось такое же.
        if (cardZoomDialog?.isShowing == true) return
        // Только блоки экстра инфо, без кнопок ответа. Владелец (09.11.2026):
        // «экран увеличения сейчас показывает всю карточку, включая кнопки,
        // которые по ошибке пытаешься нажать». Кнопки в рисунке были просто
        // нарисованы и ничего не делали — а выглядели как настоящие.
        //
        // Блоков нет (лицевая сторона) — тогда сама карточка, тоже без кнопок:
        // пункт меню «Увеличить» должен что-то открывать и там.
        val content: View = binding.extraCardsArea.takeIf {
            it.visibility == View.VISIBLE && it.width > 0 && it.height > 0
        } ?: binding.cardContent
        if (content.width <= 0 || content.height <= 0) return
        val picture = Picture()
        content.draw(picture.beginRecording(content.width, content.height))
        picture.endRecording()

        val view = ZoomImageView(this)
        // Столбец карточки прозрачный: без фона под ним чернел бы фон окна.
        val box = zoomFrame(this, view, Color.WHITE)
        // Рамка — на время разворачивания, потом снимается.
        framed(box, Color.WHITE, resources.displayMetrics.density)
        val focus = from?.let { readableColumns(it, content) }
        // В окне увеличения только рисунок, нажимать в нём нечего. Кнопки
        // звука — исключение (владелец, 29.11.2026: «можно ли её сделать
        // нажимаемой в режиме увеличения?»): запоминаем, где они на рисунке,
        // и нажатие в это место жмёт настоящую кнопку карточки.
        val soundCells = mutableListOf<Pair<android.graphics.Rect, View>>()
        collectSoundCells(content) { cell ->
            val x = leftWithin(cell, content)
            val y = topWithin(cell, content)
            soundCells += android.graphics.Rect(x, y, x + cell.width, y + cell.height) to cell
        }
        view.onTapAt = { x, y ->
            soundCells.firstOrNull { it.first.contains(x.toInt(), y.toInt()) }
                ?.second?.performClick() ?: false
        }
        view.showDrawing(
            PictureDrawable(picture),
            focus?.first ?: from?.let { topWithin(it, content) } ?: 0,
            focusLeftPx = focus?.second ?: 0,
            focusWidthPx = focus?.third ?: 0,
        )

        val dialog = Dialog(this, android.R.style.Theme_Black_NoTitleBar_Fullscreen)
        // Рост из середины при входе и уменьшение при возврате: без анимации
        // момент перехода терялся — экран просто подменялся другим.
        dialog.window?.attributes?.windowAnimations = R.style.ZoomDialogAnimation
        dialog.setContentView(box)
        dialog.setOnDismissListener {
            // onDismiss приходит В НАЧАЛЕ закрытия: здесь возвращаем рамку на
            // время схождения в точку, а картинку отпускаем, когда движение
            // закончится. Прежде очистка гасила картинку сразу, и уменьшение
            // играло на пустом окне.
            framed(box, Color.WHITE, resources.displayMetrics.density)
            view.postDelayed({ view.setImageDrawable(null) }, ZOOM_EXIT_MS)
            if (cardZoomDialog === dialog) cardZoomDialog = null
        }
        dialog.show()
        // Разглядывать карточку в рамке незачем — снимаем, когда доехала.
        box.postDelayed({ box.setBackgroundColor(Color.WHITE) }, ZOOM_ENTER_MS)
        cardZoomDialog = dialog
    }

    /**
     * Читаемые колонки таблицы в нажатом блоке: (верх, левый край, ширина).
     *
     * Жалоба владельца: «экран увеличения экстра-инфо открывается в размере в
     * точности как исходный» — то есть не увеличивает. Увеличивать надо по
     * тому, ради чего в таблицу и смотрят: по переводу и самому слову. Номер
     * слева и транскрипция справа при этом уезжают за край, и к ним можно
     * отлистнуть.
     *
     * Колонки находим по самой таблице, а не по числам: в строке четыре
     * ячейки, нужны вторая и третья. Если таблицы в блоке нет — возвращаем
     * null, и блок открывается как раньше, в натуральную величину.
     */
    private fun readableColumns(block: View, root: View): Triple<Int, Int, Int>? {
        val row = findTableRow(block) ?: return null
        val ru = row.getChildAt(1) ?: return null
        val foreign = row.getChildAt(2) ?: return null
        if (ru.width <= 0 || foreign.width <= 0) return null
        val table = row.parent as? View ?: return null
        val left = leftWithin(ru, root)
        // Сверху начинаем не с таблицы, а с её заголовка: по просьбе владельца
        // «чтобы влезал заголовок над таблицей». Без него на экране оказывалась
        // безымянная сетка — непонятно, огласовки это, однокоренные или группа
        // тега. По ширине ничего не меняется: заголовок стоит выше, а не левее.
        val anchor = headingAbove(table) ?: table
        return Triple(topWithin(anchor, root), left, ru.width + foreign.width)
    }

    /** Ближайшая надпись над таблицей — её заголовок, если он есть. */
    private fun headingAbove(table: View): View? {
        val parent = table.parent as? ViewGroup ?: return null
        for (i in parent.indexOfChild(table) - 1 downTo 0) {
            val v = parent.getChildAt(i)
            if (v.visibility != View.VISIBLE) continue
            return if (v is TextView && v.text.isNotBlank()) v else null
        }
        return null
    }

    /** Первая строка таблицы внутри блока: ряд ровно из четырёх ячеек. */
    private fun findTableRow(block: View): ViewGroup? {
        val group = block as? ViewGroup ?: return null
        if (group is LinearLayout && group.orientation == LinearLayout.HORIZONTAL &&
            group.childCount == 4 && (0 until 4).all { group.getChildAt(it) is TextView }) {
            return group
        }
        for (i in 0 until group.childCount) {
            val found = findTableRow(group.getChildAt(i))
            if (found != null) return found
        }
        return null
    }

    /** Все видимые кнопки звука внутри view (по метке SOUND_CELL_TAG). */
    private fun collectSoundCells(view: View, found: (View) -> Unit) {
        if (view.visibility != View.VISIBLE) return
        if (view.tag == SOUND_CELL_TAG && view.width > 0 && view.height > 0) {
            found(view)
            return
        }
        val group = view as? ViewGroup ?: return
        for (i in 0 until group.childCount) collectSoundCells(group.getChildAt(i), found)
    }

    /** Насколько правее начала столбца стоит ячейка: сумма отступов по дереву. */
    private fun leftWithin(view: View, root: View): Int {
        var x = 0
        var v: View? = view
        while (v != null && v !== root) {
            x += v.left
            v = v.parent as? View
        }
        return x
    }

    /** Насколько ниже начала столбца стоит блок: сумма отступов по дереву. */
    private fun topWithin(view: View, root: View): Int {
        var y = 0
        var v: View? = view
        while (v != null && v !== root) {
            y += v.top
            v = v.parent as? View
        }
        return y
    }

    /** Нажатие на блок карточки — открыть его на весь экран. */
    private fun makeZoomable(block: View) {
        block.isClickable = true
        block.setOnClickListener { openCardZoom(block) }
    }

    override fun onCreateOptionsMenu(menu: Menu): Boolean {
        menu.add(0, MENU_ZOOM,    0, "🔍 Увеличить")
        menu.add(0, MENU_REFRESH, 1, "↺ Обновить")
        menu.add(0, MENU_STATS,   2, "📊 Статистика")
        menu.add(0, MENU_RESTART, 3, "🔄 Начать заново")
        return true
    }

    override fun onOptionsItemSelected(item: MenuItem): Boolean {
        if (item.itemId == MENU_ZOOM) {
            openCardZoom(null)
            return true
        }
        if (item.itemId == MENU_REFRESH) {
            loadSession()
            return true
        }
        if (item.itemId == MENU_STATS) {
            startActivity(Intent(this, StatsActivity::class.java).apply {
                putExtra("language_id", languageId)
                putExtra("language_name", intent.getStringExtra("language_name") ?: "")
            })
            return true
        }
        if (item.itemId == MENU_RESTART) {
            confirmRestart()
            return true
        }
        return super.onOptionsItemSelected(item)
    }

    /**
     * Спросить и перезапустить. Одно и то же и для меню, и для кнопки в плашке:
     * плашка советует перезапустить сессию, и ход к этому должен быть прямо в
     * ней, а не через меню — но подтверждение нужно одинаковое, сброс круга
     * необратим.
     */
    private fun confirmRestart() {
        AlertDialog.Builder(this)
            .setTitle("Начать заново?")
            .setMessage("Текущая сессия будет сброшена. Слова начнутся с начала.")
            .setPositiveButton("Начать") { _, _ -> restartSession() }
            .setNegativeButton("Отмена", null)
            .show()
    }

    private fun restartSession() {
        setLoading(true)
        lifecycleScope.launch {
            // Закрытие сессии на сервере — необязательный шаг: если он не дошёл,
            // локальный сброс всё равно должен произойти, иначе кнопка «Начать
            // заново» снова выглядит как ничего не делающая.
            NetworkRetry.call(onStatus = { showConnectionStatus(it) }) { api ->
                api.endSession(userId, languageId)
            }
            clearConnectionStatus()
            sessionId = null
            // Reset the offline side too. Without this, restarting with no network
            // fell through to enterOfflineFromStore(), which positions the engine at
            // lastWordId — so "начать заново" landed back on the very same word and
            // looked like it did nothing.
            lastWordId = null
            // Не просто в начало партии, а в начало ОСТАВШЕГОСЯ: онлайн сервер
            // пересчитывает набор на день и уже отвеченное не выдаёт, офлайн
            // должен вести себя так же.
            OfflineCache.excludeAnswered(userId, languageId)
            // Новый круг — счёт с нуля, в том числе офлайновый отсчёт.
            baseCorrect = 0; baseWrong = 0; baseHistory = emptyList()
            baseWords = mutableSetOf()
            localRatings.clear()
            sessionProgress = null
            offline = null
            OfflineCache.clearProgress(userId, languageId)
            loadSession()
        }
    }

    // ── Session loading ────────────────────────────────────────────────────────

    /** «Потянуть вниз» — для проверок. */
    @VisibleForTesting
    fun refreshForTest() = refresh()

    /**
     * Поставить отметку «звучит сейчас» на вариант (для проверок).
     *
     * Сам звук в проверках не играет: MediaPlayer там заглушка, и дождаться от
     * неё перехода к следующему файлу нельзя. Проверяется то, что видно
     * человеку, — как отмечен звучащий вариант и снимается ли отметка.
     */
    @VisibleForTesting
    fun markPlayingForTest(option: Int?) = markPlayingOption(option)

    /** Плашка ожидания сети — для проверок: настоящую сеть тут не подождать. */
    @VisibleForTesting
    fun showWaitingForTest(status: NetworkRetry.Status) = showConnectionStatus(status)

    @VisibleForTesting
    fun clearWaitingForTest() = clearConnectionStatus()

    /**
     * «Потянуть вниз» — обновить то, что на экране, не уходя с этого слова.
     *
     * Владелец (18.11.2026): «на карточке вопроса — нормально, просто обновляет
     * экран; на карточке ответа — переходит на следующее слово». Обновление
     * спрашивало у сервера текущую карточку. Но ответы идут через партию на
     * телефоне и уходят на сервер пачкой, а пачка двигает серверную сессию
     * дальше: на вопросе сервер ещё стоит на этом слове, на ответе — уже на
     * следующем. Обновление и показывало следующее слово, проскакивая ответ
     * вместе с «ой, все-таки не знаю».
     *
     * На стороне ответа слово уже отвечено, спрашивать сервер не о чем:
     * дорисовываем ту же карточку и отправляем накопленное. Следующее слово —
     * по кнопке, как и было.
     *
     * На стороне вопроса сервер спрашиваем — прогресс общий для всех платформ,
     * и если там уже другое слово, показываем его. Но если то же самое,
     * оставляем показанную карточку. Владелец (21.11.2026): «„потянуть вниз“ на
     * карточке вопроса иногда меняет тип вопроса». Вопрос из партии на телефоне,
     * а тип вопроса (что показать до ответа, выбор из вариантов) партия и
     * серверная сессия выбирают каждая своим жребием; серверный вариант того же
     * слова и подменял показанный.
     */
    private fun refresh() {
        val card = currentCard
        if (card == null || !card.show_answer) { loadSession(keep = card); return }
        ++studyGeneration                    // запоздалый ответ сервера экран не трогает
        renderCard(card)
        checkStaleThenFlush()
        setLoading(false)
    }

    /**
     * Спросить сервер только об одном — не устарела ли сессия, — и отправить
     * накопленное. Карточку на экране не трогает.
     *
     * Владелец (16.12.2026): «с утра обновил экран несколько раз — должно быть
     * сообщение, что сессия устарела, его не было». Устаревание видно только в
     * ответе на запрос сессии, а его не было ни при обновлении карточки ответа
     * (там сервер не спрашивают нарочно, см. refresh), ни при возврате на
     * экран, оставленный открытым со вчера.
     *
     * Сначала спрашиваем, потом отправляем: так порядок не зависит от того,
     * освежает ли пачка сессию на сервере.
     */
    private fun checkStaleThenFlush() {
        val generation = studyGeneration
        lifecycleScope.launch {
            val stale = runCatching {
                BLSClient.api.getSession(userId, languageId).body()?.session_stale == true
            }.getOrDefault(false)
            if (stale && generation == studyGeneration) showStaleNotice()
            flushOutboxInBackground()
        }
    }

    private var resumedOnce = false

    override fun onResume() {
        super.onResume()
        // Первый показ уже спрашивает сессию целиком (loadSession в onCreate).
        if (resumedOnce && ::userId.isInitialized) checkStaleThenFlush()
        resumedOnce = true
    }

    private fun showStaleNotice() {
        // Плашка сама предлагает начать заново — эти слова и есть ссылка.
        offlineBannerShown = false
        showNotice(binding.staleNotice, binding.tvStaleSession, binding.linkRestartStale,
                   "⏰ Сессия устарела — вы давно не занимались. "
                   + "Можно продолжить или начать заново.",
                   phrase = "начать заново")
    }

    /** @param keep вопрос на экране: остаётся, если сервер стоит на том же слове (см. refresh). */
    private fun loadSession(keep: Card? = null) {
        val generation = ++studyGeneration
        setLoading(true)
        lifecycleScope.launch {
            try {
                // Накопленное офлайном отправляем ДО того, как спросить сессию.
                // Иначе сервер отвечает со старого места — того, где пропала
                // сеть, — мы его показываем, а пачка долетает следом и двигает
                // сессию. Со стороны это выглядит как возврат назад, а потом
                // перескок через слово.
                if (OfflineCache.pendingCount() > 0) {
                    runCatching { OutboxSync.flush() }
                }
                if (generation != studyGeneration) return@launch
                if (OfflineCache.loadOutbox().any { it.userId == userId && it.languageId == languageId }) {
                    if (offline != null) {
                        syncFailed = true
                        showOfflineBanner()
                        return@launch
                    }
                    if (enterOfflineFromStore() != OfflineEntry.NO_BUNDLE) return@launch
                }
                val resp = NetworkRetry.call(onStatus = {
                    if (generation == studyGeneration) showConnectionStatus(it)
                }) { api ->
                    var r = api.getSession(userId, languageId)
                    if (!r.isSuccessful || r.body()?.session_id == null) {
                        r = api.startSession(StartSessionRequest(userId, languageId))
                    }
                    r
                }
                if (generation != studyGeneration) return@launch
                clearConnectionStatus()
                if (resp == null) {
                    // Сервер недостижим — учимся из кеша, не заставляя ждать впустую.
                    // Здесь нажатия пользователя не ждут применения, поэтому любое
                    // положение курсора годится: лишь бы было что показать.
                    if (enterOfflineFromStore() == OfflineEntry.NO_BUNDLE) {
                        showError("Нет сети и нет сохранённой сессии для офлайн-работы")
                    }
                    return@launch
                }
                offline = null  // back online
                localRatings.clear()
                handleResponse(resp.body(), keep)
                // Оставшееся (если что-то не подтвердилось) и свежая партия —
                // фоном, экран их не ждёт.
                flushOutboxInBackground()
                prefetchBundleInBackground()
            } catch (e: Exception) {
                if (generation != studyGeneration) return@launch
                // Network is down — fall back to the cached bundle if we have one.
                if (enterOfflineFromStore() == OfflineEntry.NO_BUNDLE) {
                    showError("Нет сети и нет сохранённой сессии для офлайн-работы")
                    Toast.makeText(this@StudyActivity, "[${e.javaClass.simpleName}] ${e.message}", Toast.LENGTH_LONG).show()
                }
            } finally {
                if (generation == studyGeneration) setLoading(false)
            }
        }
    }

    /**
     * Подкачать офлайн-партию фоном; экран её не ждёт.
     *
     * Сначала спрашиваем настройки — запрос лёгкий, одна запись, — и по ним
     * решаем, нужно ли качать саму партию: её размер теперь выбирает человек, и
     * на пятистах словах это около восьми мегабайт. Настройки сохраняем в любом
     * случае: без сети экран настроек показывает именно их.
     */
    private fun prefetchBundleInBackground() {
        lifecycleScope.launch {
            runCatching {
                val settings = BLSClient.api.getSettings(userId, languageId).body()
                val wanted = bundleSizeOf(settings)
                val stored = OfflineCache.loadBundle(userId, languageId)
                if (!BundleRefresh.needed(stored, wanted, System.currentTimeMillis())) {
                    if (settings != null && stored != null && offline == null) {
                        OfflineCache.saveBundle(stored.copy(settings = settings))
                    }
                    return@runCatching
                }
                val resp = BLSClient.api.getBundle(userId, languageId)
                val body = resp.body()
                if (resp.isSuccessful && body != null && body.words.isNotEmpty() &&
                    offline == null) {
                    OfflineCache.saveBundle(
                        StoredBundle(userId, languageId, body.words, cursor = 0,
                                     settings = body.settings.ifEmpty { settings ?: emptyMap() },
                                     requestedSize = wanted,
                                     savedAt = System.currentTimeMillis())
                    )
                    // Phase 3: pull each word's sounds into the on-disk cache so audio
                    // plays offline too. Returns immediately — AudioCache downloads in
                    // parallel on its own process-lifetime scope, so leaving this screen
                    // no longer cancels the download halfway.
                    AudioCache.prefetch(body.words.flatMap { it.sounds })
                }
            }
        }
    }

    /** Flush any accumulated offline results; never blocks the UI. */
    private fun flushOutboxInBackground() {
        lifecycleScope.launch { runCatching { OutboxSync.flush() } }
    }

    // ── Offline study loop ───────────────────────────────────────────────────────

    /**
     * Показать, что происходит с соединением, пока идут попытки.
     *
     * Без этого нажатие кнопки при недостижимом сервере выглядело как «ничего не
     * произошло»: экран замирал на время таймаута.
     *
     * Плашка лежит ПОВЕРХ карточки, а не в её столбце. Встроенная в поток, она
     * сдвигала всё вниз, и по нижней части экрана это читалось как переход к
     * следующему слову: приходилось перечитывать карточку, чтобы понять, что
     * ничего не изменилось. Своя плашка нужна и затем, чтобы не делить место с
     * restart_notice — то сообщение про саму сессию и к связи отношения не имеет.
     */
    /**
     * Плашка состояния связи — и прямое разрешение не ждать её.
     *
     * Владелец, 04.11.2026: связь пропала, висела плашка соединения, он не
     * дождался и нажал ответ — и всё прошло. «Если это осознанная реализация,
     * получилось хорошо: попытки коннекта не останавливают процесс».
     *
     * Осознанной она не была: блокировки кнопок в экране нет вовсе, setLoading
     * только показывает полоску. Работало это потому, что от двойной записи
     * прикрывают две защиты, поставленные для другого: word_processed на
     * сервере и offlineCurrentRecorded в офлайн-движке. Поведение решено
     * оставить и закрепить проверками — а плашка теперь говорит об этом прямо,
     * иначе она читается как «подожди, не трогай».
     */
    private fun showConnectionStatus(status: NetworkRetry.Status) {
        connectionHandler.removeCallbacksAndMessages(null)
        if (status.attempt == 1) {
            // Первая попытка короткая: живой сервер отвечает за десятки мс, и
            // показывать «соединяемся» на каждое нажатие значило бы мигать
            // плашкой впустую. Но если ответа нет и через полсекунды, молчать
            // нельзя — жалоба владельца: «до первого сообщения про таймаут
            // непонятно, ждём или зависло».
            connectionHandler.postDelayed({
                binding.tvConnection.text = connectionNoticeText(status)
                binding.tvConnection.visibility = View.VISIBLE
            }, FIRST_WAIT_NOTICE_MS)
            return
        }
        binding.tvConnection.text = connectionNoticeText(status)
        binding.tvConnection.visibility = View.VISIBLE
    }

    /**
     * Текст плашки отдельной функцией — чтобы её можно было проверить.
     *
     * Внутри showConnectionStatus наблюдать её нечем: плашка живёт десятки
     * миллисекунд между попытками и снимается сразу после ответа, так что
     * проверка «успеть увидеть» была бы шаткой, а шаткая проверка хуже
     * отсутствующей — её отключают первой.
     */
    @VisibleForTesting
    fun connectionNoticeText(status: NetworkRetry.Status): String =
        if (status.attempt == 1) "⏳ ${status.message}\n$ANSWER_WHILE_CONNECTING"
        else "${status.message}\n$ANSWER_WHILE_CONNECTING"

    private fun clearConnectionStatus() {
        connectionHandler.removeCallbacksAndMessages(null)
        binding.tvConnection.visibility = View.GONE
    }

    /** Чем закончилась попытка уйти в офлайн. */
    private enum class OfflineEntry {
        /** Кеша нет — офлайн невозможен. */
        NO_BUNDLE,
        /** Офлайн начат, но с сохранённого места: слова с экрана в партии нет. */
        OTHER_WORD,
        /** Офлайн начат ровно на том слове, что было на экране. */
        SAME_WORD,
    }

    /**
     * Switch to offline mode using the cached bundle, positioned at the current word.
     *
     * Возвращает [OfflineEntry.OTHER_WORD], если слова с экрана в кеше нет:
     * движок тогда стоит на сохранённом курсоре, и применять к нему нажатие
     * пользователя нельзя — оценка ушла бы в outbox (и дальше на сервер) за
     * чужое слово, молча и без следов.
     */
    private fun enterOfflineFromStore(render: Boolean = true): OfflineEntry {
        val eng = OfflineEngine.fromStore(userId, languageId) ?: return OfflineEntry.NO_BUNDLE
        val sameWord = eng.positionAtWord(lastWordId)
        if (!eng.hasCurrent()) return OfflineEntry.NO_BUNDLE
        offline = eng
        syncOnline = false
        syncFailed = true
        offlineCurrentRecorded = false
        offlineScoredKnow = false
        // Экран открыт заново без связи: отсчёт берём с диска, иначе счётчики
        // покажут ноль, хотя человек сегодня уже занимался.
        val saved = OfflineCache.loadProgress(userId, languageId)
        if (baseCorrect == 0 && baseWrong == 0 && baseHistory.isEmpty()) {
            saved?.let {
                baseCorrect = it.correct; baseWrong = it.wrong; baseHistory = it.history
                localRatings.putAll(it.localRatings.orEmpty())
            }
        }
        if (sessionProgress == null) sessionProgress = saved?.session
        if (sessionProgress == null) {
            eng.frontCard()?.let { card ->
                // Совместимость со старым кешем: в нём есть серверный размер,
                // а после офлайн-перезапуска известные слова исключены из круга.
                val completed = localRatings.keys.count { it != eng.currentWordId() }
                val position = if (eng.excludedCount > 0) eng.cursor + 1
                    else maxOf(card.meta.session_pos, baseHistory.size + completed + 1)
                sessionProgress = sessionProgressOf(card).copy(
                    wordId = eng.currentWordId().orEmpty(), position = position,
                    total = sessionProgressOf(card).total?.let {
                        (it - eng.excludedCount).coerceAtLeast(0)
                    },
                    wordsForToday = (card.meta.words_for_today - eng.excludedCount).coerceAtLeast(0))
            }
        }
        // render=false, когда вызывающий тут же применит нажатие пользователя и
        // отрисует результат сам. Иначе экран рисовался ДВАЖДЫ: сначала вопрос
        // текущего слова, следом — результат действия. Со стороны это выглядело
        // как проскочивший экран: нажал «Знаю» при пропавшей сети и увидел, как
        // мимо мелькнул вопрос, прежде чем показался ответ.
        if (render) {
            renderOfflineCurrent(showAnswer = false)
        }
        Toast.makeText(this, "Нет сети — занимаемся офлайн", Toast.LENGTH_SHORT).show()
        return if (sameWord) OfflineEntry.SAME_WORD else OfflineEntry.OTHER_WORD
    }

    /** Подключить кеш только к тому слову, которое действительно видно человеку. */
    private fun useLocalStudy(): Boolean {
        if (offline != null) return true
        val card = currentCard ?: return false
        if (lastWordId.isNullOrBlank()) return false
        val stored = OfflineCache.loadBundle(userId, languageId) ?: return false
        // Устаревшую партию при связи не подключаем — см. BundleRefresh.usableOnline.
        if (!BundleRefresh.usableOnline(stored, System.currentTimeMillis())) return false
        val engine = OfflineEngine(stored)
        if (!engine.positionAtWord(lastWordId) || !engine.hasCurrent()) return false
        offline = engine
        syncOnline = false
        syncFailed = false
        val scored = baseWords.contains(lastWordId)
        val rating = card.meta.pending_result ?: if (card.buttons.any {
            it.offline_effect == "advance"
        }) "know" else "dont_know"
        offlineCurrentRecorded = scored
        offlineScoredKnow = scored && rating == "know"
        if (scored) {
            // Текущая оценка уже входит в серверный отсчёт. Переносим её в
            // изменяемую локальную часть, чтобы последующая поправка её заменяла.
            if (rating == "know") baseCorrect-- else if (rating == "dont_know") baseWrong--
            baseWords.remove(lastWordId)
            localRatings[lastWordId!!] = rating
        }
        clearConnectionStatus()
        setLoading(false)
        return true
    }

    private fun sessionProgressOf(card: Card): SessionProgress = SessionProgress(
        wordId = card.meta.word_id,
        position = card.meta.session_pos.takeIf { it > 0 } ?: (card.meta.result_history.size + 1),
        total = card.meta.session_total?.takeIf { it > 0 }
            ?: card.meta.words_for_today.takeIf { it > 0 },
        wordsForToday = card.meta.words_for_today,
    )

    private fun saveLocalProgress() {
        OfflineCache.saveProgress(userId, languageId, baseCorrect, baseWrong, baseHistory,
            localRatings.toMap(), sessionProgress)
    }

    /** Ответ на слово, которого нет в офлайн-партии, записывать некуда — объясняем. */
    private fun warnOfflineWordMissing() {
        Toast.makeText(
            this,
            "Нет сети, а это слово не сохранено для офлайна — ответ не записан. " +
                    "Продолжаем с сохранённого места.",
            Toast.LENGTH_LONG,
        ).show()
    }

    /**
     * Apply a card-button action locally against the cached bundle.
     * Semantics come from the button itself (server-declared in the bundle);
     * OfflineSemantics is a compat fallback for bundles cached before those fields.
     */
    private fun handleOfflineAction(btn: CardButton) {
        offline ?: return
        val effect = btn.offline_effect ?: OfflineSemantics.effectFor(btn.id) ?: return
        when (effect) {
            "reveal_answer" -> {
                recordOffline(btn.offline_rating ?: "dont_know")
                renderOfflineCurrent(showAnswer = true)
            }

            // «Ой, все-таки не знаю»: записать поправку и ПЕРЕЙТИ ДАЛЬШЕ —
            // ровно то, что делает онлайн. Там /reconsider ставит «не знаю» и
            // сразу листает; офлайн же возвращал на вопрос того же слова, и
            // человеку приходилось отвечать «не знаю» второй раз, чтобы
            // сдвинуться. Жалоба владельца: «ожидаю что перейду на следующее
            // слово — так в онлайн режиме».
            //
            // Поправка без сети пишется более поздним ответом в очередь:
            // сервер применяет последний по времени, иначе отменить
            // засчитанное знакомым было бы нечем.
            //
            // Если оценки с кнопкой не пришло (старый сервер — действие
            // подставляет OfflineSemantics по id кнопки), листать нельзя:
            // поправку никто не записал, и переход потерял бы её молча.
            // Тогда остаётся прежнее поведение — назад к вопросу.
            "reveal_question" -> {
                val rating = btn.offline_rating
                if (rating != null) {
                    recordOffline(rating, correction = true)
                    advanceOffline()
                } else {
                    renderOfflineCurrent(showAnswer = false)
                }
            }

            // «Знаю»: записать оценку и ПОКАЗАТЬ ответ, не листая дальше — так же,
            // как онлайн know_word(). Раньше эта кнопка была помечена submit, и
            // офлайн перебрасывал сразу на следующее слово, минуя карточку с
            // переводом и транскрипцией.
            "record_and_reveal" -> {
                val r = btn.offline_rating ?: OfflineSemantics.ratingFor(btn.id, btn.rating)
                recordOffline(r, explicit = true)
                renderOfflineCurrent(showAnswer = true)
            }

            // Оценка уже записана — здесь только переход, иначе результат уйдёт дважды.
            "advance" -> advanceOffline()

            "submit" -> {
                val r = btn.offline_rating ?: OfflineSemantics.ratingFor(btn.id, btn.rating)
                recordOffline(r, correction = btn.id == "toggle_skip")
                advanceOffline()
            }
        }
    }

    /** Apply a pick-mode answer locally against the cached bundle. */
    private fun handleOfflinePick(selectedWordId: String) {
        val eng = offline ?: return
        val option = (currentCard?.pick_options ?: eng.frontCard()?.pick_options)
            ?.options?.firstOrNull { it.word_id == selectedWordId }
        // Rating is server-declared per option; fall back to is_correct for old bundles.
        val rating = when {
            selectedWordId == "dont_know" -> "dont_know"
            option?.offline_rating != null -> option.offline_rating
            else -> if (option?.is_correct == true) "know" else "dont_know"
        }
        lastPickAnswerResult = when {
            selectedWordId == "dont_know" -> PickOutcome.DONT_KNOW
            rating == "know" -> PickOutcome.CORRECT
            else -> PickOutcome.WRONG
        }
        recordOffline(rating)
        // Reveal the answer; the word is already banked, so any follow-up just advances.
        renderOfflineCurrent(showAnswer = true)
    }

    /**
     * Записать оценку текущего слова в очередь.
     *
     * @param correction поправка к уже записанному ответу («Ой, все-таки не
     *        знаю»). Защиту от повторной записи она обходит намеренно: сервер
     *        применяет ответы по времени, и более поздний перекрывает прежний —
     *        иначе отменить засчитанное знакомым без сети было бы нечем.
     */
    /**
     * @param correction поправка к уже записанному ответу («Ой, все-таки не
     *        знаю»): защиту от повторной записи обходит намеренно — сервер
     *        применяет ответы по времени, и более поздний перекрывает прежний.
     * @param explicit человек сам нажал оценку на карточке вопроса. Такой ответ
     *        тоже обходит защиту: после поправки он возвращается к вопросу и
     *        отвечает заново, и этот ответ обязан быть записан. Защита нужна
     *        только от АВТОМАТИЧЕСКОЙ второй записи — когда после «Знаю»
     *        нажимают «Дальше», и переход пытается записать ещё один ответ.
     */
    private fun recordOffline(rating: String, correction: Boolean = false,
                              explicit: Boolean = false) {
        val eng = offline ?: return
        if (offlineCurrentRecorded && !correction && !explicit) return
        val wordId = eng.currentWordId() ?: return
        localRatings[wordId] = rating
        eng.record(rating)
        saveLocalProgress()
        offlineCurrentRecorded = true
        offlineScoredKnow = rating == "know"
        probeNetworkInBackground()
    }

    /** Синхронизация подтверждает записи, но никогда не подменяет текущую карточку. */
    private fun probeNetworkInBackground() {
        val engine = offline ?: return
        if (syncJob?.isActive == true) return
        syncJob = lifecycleScope.launch {
            while (offline === engine) {
                val before = OfflineCache.loadOutbox()
                    .filter { it.userId == userId && it.languageId == languageId }
                    .map { it.event_id }.toSet()
                if (before.isEmpty()) return@launch
                OutboxSync.flush()
                if (offline !== engine) return@launch
                val after = OfflineCache.loadOutbox()
                    .filter { it.userId == userId && it.languageId == languageId }
                    .map { it.event_id }.toSet()
                syncOnline = after.isEmpty()
                if (syncOnline) {
                    syncFailed = false
                    offlineBannerShown = false
                    binding.staleNotice.visibility = View.GONE
                    // На границе кеша новой карточки ещё нет. Только здесь
                    // допускается загрузка следующей партии из сети.
                    if (engine.atEnd()) loadSession()
                    return@launch
                }
                syncFailed = true
                showOfflineBanner()
                if (after.any { it in before }) return@launch // отказ/частичный ACK: сохранить остаток
                // Пока ждали ACK, человек уже ответил на другие слова: отправляем их по порядку.
            }
        }
    }

    private fun advanceOffline() {
        val eng = offline ?: return
        eng.advance()
        offlineCurrentRecorded = false
        offlineScoredKnow = false
        if (eng.atEnd()) {
            if (OfflineCache.loadOutbox().none { it.userId == userId && it.languageId == languageId }) {
                loadSession()
            } else {
                showAllDone(offline = true)
                probeNetworkInBackground()
            }
        } else {
            renderOfflineCurrent(showAnswer = false)
            probeNetworkInBackground()
        }
    }

    private fun renderOfflineCurrent(showAnswer: Boolean) {
        val eng = offline ?: return
        // Засчитанное знакомым показываем той стороной, где есть отмена:
        // офлайн раньше показывал карточку «до ответа», и отменить оценку было
        // нечем — слово уходило выученным, а интервал повторения растягивался.
        val card = when {
            !showAnswer -> eng.frontCard()
            offlineScoredKnow -> eng.knownCard()
            else -> eng.answerCard()
        }
        if (card == null) { showOfflineDone(); return }
        renderCard(withOfflineProgress(card))
        showOfflineBanner()
    }

    /**
     * Дописать в карточку то, что сделано офлайн: счётчики и полоску прогресса.
     *
     * Карточки партии отрисованы заранее, и счётчики в них заморожены на момент
     * скачивания — одинаковые у всех слов, потому что build_bundle двигает
     * вперёд только позицию. Внизу экрана поэтому ничего не менялось, сколько бы
     * слов человек ни прошёл офлайн.
     *
     * Локальные оценки сохраняются независимо от очереди отправки: ACK удаляет
     * событие из outbox, но не должен менять уже показанный прогресс. Пропуски
     * не считаются ни правильными ответами, ни ошибками.
     */
    /** Тот же текст, что у card_builder.restart_notice_text на сервере. */
    private fun restartNoticeText(incorrect: Int, limit: Int): String? =
        if (limit <= 0 || incorrect < limit) null
        else "⚠️ Ошибок в сессии: $incorrect, лимит: $limit. " +
            "Рекомендуется перезапустить сессию и повторить слова с начала."

    private fun withOfflineProgress(card: Card): Card {
        val eng = offline
        // Ответы прошлых кругов в счёт не идут: перезапуск вывел их из партии,
        // и засчитывать их в «готово» нового круга значило бы показывать
        // прогресс, которого в нём нет.
        // По одному ответу на СЛОВО, последнему по времени.
        //
        // В очереди на одно слово бывает несколько записей: поправка «ой,
        // все-таки не знаю» дописывает вторую, а повторный ответ — третью.
        // Считая записи, экран показывал «в сессии: 3» на первом же слове и
        // завышал «готово».
        val ratings = localRatings + OfflineCache.loadOutbox()
            .filter { it.userId == userId && it.languageId == languageId }
            .sortedBy { it.ts }
            .associate { it.word_id to it.rating }
        val done = ratings
            .filterKeys { eng == null || !eng.isExcluded(it) }
            .filterKeys { it !in baseWords }      // уже в отсчёте — не считать снова
            .values.toList()
        val meta = card.meta
        // Размер сессии и позиция не зависят от вместимости кеша. Кеш может
        // содержать 300 слов при сессии из пяти или начинаться со 105-го шага.
        val total = sessionProgress?.total ?: meta.session_total?.takeIf { it > 0 }
            ?: meta.words_for_today.takeIf { it > 0 }
        if (done.isEmpty() && total == null) return card
        val anchor = sessionProgress
        val anchorIndex = anchor?.let { eng?.indexOfWord(it.wordId) }
        val pos = if (anchor != null && anchorIndex != null && eng != null) {
            (anchor.position + eng.cursor - anchorIndex).coerceAtLeast(1)
        } else {
            meta.session_pos.takeIf { it > 0 } ?: (baseHistory.size + done.size + 1)
        }
        val counter = when {
            total == null -> meta.session_counter_text
            pos >= total -> "(завершающее в текущей сессии: $pos)"
            else -> "(в сессии: $pos из $total)"
        }
        val wrong = baseWrong + done.count { it == "dont_know" }
        // Предупреждение о перезапуске — по счётчику ошибок, который растёт
        // здесь, а не по замороженному в карточке на момент скачивания:
        // иначе офлайн оно не появлялось бы никогда.
        val notice = restartNoticeText(wrong, meta.restart_limit) ?: card.restart_notice
        return card.copy(restart_notice = notice, meta = meta.copy(
            correct_count = baseCorrect + done.count { it == "know" },
            incorrect_count = wrong,
            result_history = baseHistory + done.filter { it != "skip" },
            session_pos = pos,
            session_counter_text = counter,
            session_total = total ?: meta.session_total,
            words_for_today = sessionProgress?.wordsForToday ?: meta.words_for_today,
        ))
    }

    /**
     * Показать плашку, сделав ссылкой сами слова о перезапуске.
     *
     * Жалоба владельца: «сделать не отдельной строкой, а прямо в тексте, на
     * словах о рекомендации перезапуска». Отдельная строка — это ещё один
     * предмет на экране; слово, по которому можно нажать, не занимает ничего.
     *
     * Текст плашки приходит с сервера, и слов в нём может не оказаться (сервер
     * старее приложения или текст переписали). Тогда показываем запасную
     * ссылку отдельной строкой: потерять ход к действию нельзя.
     */
    private fun showNotice(box: View, textView: TextView, fallback: View,
                           text: String, phrase: String?) {
        // Отдельная переменная, а не phrase: из «нашлось» компилятор не выводит
        // «не null», и ниже понадобилась бы длина.
        val words = phrase.orEmpty()
        val at = if (words.isEmpty()) -1 else text.indexOf(words)
        if (at < 0) {
            textView.text = text
            textView.movementMethod = null
            fallback.visibility = if (phrase == null) View.GONE else View.VISIBLE
        } else {
            val span = SpannableString(text)
            span.setSpan(object : ClickableSpan() {
                override fun onClick(widget: View) = confirmRestart()
                override fun updateDrawState(ds: TextPaint) {
                    // Цвет оставляем плашкин: синяя ссылка на жёлтом фоне
                    // выглядит чужой. Подчёркивание и насыщенность говорят
                    // «сюда можно нажать» не хуже.
                    ds.isUnderlineText = true
                    ds.isFakeBoldText = true
                }
            }, at, at + words.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            textView.text = span
            textView.movementMethod = LinkMovementMethod.getInstance()
            fallback.visibility = View.GONE
        }
        box.visibility = View.VISIBLE
    }

    /** Плашка офлайна/синхронизации сейчас на экране (её текст зависит от карточки). */
    private var offlineBannerShown = false

    @androidx.annotation.VisibleForTesting
    internal fun showOfflineBanner() {
        val pending = OfflineCache.loadOutbox().count { it.userId == userId && it.languageId == languageId }
        if (!syncFailed && pending == 0) {
            offlineBannerShown = false
            binding.staleNotice.visibility = View.GONE
            return
        }
        offlineBannerShown = true
        // Без ссылки вовсе: сообщение об офлайне ничего не советует перезапускать.
        showNotice(binding.staleNotice, binding.tvStaleSession, binding.linkRestartStale,
                   offlineBannerText(pending, syncFailed,
                                     canAnswer = currentCard?.buttons?.isNotEmpty() == true),
                   phrase = null)
    }

    private fun showOfflineDone() {
        offline = null
        flushOutboxInBackground()
        showAllDone(offline = true)
        // Карточка уже говорит всё; плашка сверху повторяла бы её слово в слово.
        offlineBannerShown = false
        binding.staleNotice.visibility = View.GONE
    }

    private fun handleResponse(resp: SessionResponse?, keep: Card? = null) {
        if (resp == null) { showError("Нет ответа от сервера"); return }
        sessionId = resp.session_id
        if (resp.session_stale) {
            showStaleNotice()
        } else {
            offlineBannerShown = false
            binding.staleNotice.visibility = View.GONE
        }
        val card = resp.card
        if (card == null) {
            showAllDone()
        } else if (keep != null && !keep.show_answer && !card.show_answer &&
                   keep.meta.word_id.isNotEmpty() && keep.meta.word_id == card.meta.word_id) {
            renderCard(keep)                 // то же слово — тот же вопрос (см. refresh)
        } else {
            renderCard(card)
        }
    }

    // ── Card rendering ─────────────────────────────────────────────────────────

    private fun renderCard(card: Card) {
        val renderGeneration = ++cardRenderGeneration
        currentCard = card
        // Плашка синхронизации, показанная над пустым экраном, теперь может
        // сказать «можно продолжать» — пересобираем её текст.
        if (offlineBannerShown && binding.staleNotice.visibility == View.VISIBLE) showOfflineBanner()
        val meta = card.meta
        if (meta.word_id.isNotEmpty()) lastWordId = meta.word_id
        // Пока мы в сети, запоминаем счётчики: с них продолжит офлайн.
        if (offline == null) {
            // И само место в круге — тоже. Курсор офлайн-партии двигали только
            // офлайновые ответы; экран, открытый без сети, садился на то место,
            // где курсор застыл в прошлый раз, и это выглядело как перескок на
            // чужое слово. См. OfflineCache.rememberPlace.
            if (meta.word_id.isNotEmpty()) {
                OfflineCache.rememberPlace(userId, languageId, meta.word_id)
            }
            baseCorrect = meta.correct_count
            baseWrong = meta.incorrect_count
            baseHistory = meta.result_history
            // Сервер посчитал всё сам — своих «уже учтённых» больше нет.
            //
            // Кроме одного случая: текущее слово сервер МОГ уже засчитать, а
            // карточку показать как вопрос. Так бывает после возврата «ой,
            // все-таки не знаю»: BLS ставит счёт 0, прибавляет ошибку и
            // возвращает к вопросу. Если человек в этот момент отвечает без
            // сети, его ответ попадает в очередь — и прибавлялся к счётчикам
            // ВТОРЫМ: на одном слове выходило «готово 2».
            //
            // Узнаём по разнице: правильные с ошибками сервер прибавляет сразу
            // при оценке, а историю ответов пополняет только на переходе к
            // следующему слову. Значит, счётчики впереди истории ровно тогда,
            // когда текущее слово уже посчитано, но ещё не пройдено.
            //
            // Догадка по разнице подвела 14.12.2026: ответ на предыдущее слово
            // сервер засчитал четырежды (повторы запроса), счётчики навсегда
            // ушли вперёд истории, и КАЖДОЕ следующее слово выглядело
            // засчитанным. Ответ на него телефон выбрасывал, сервер так и
            // стоял на нём, и при следующем обращении к серверу занятие
            // возвращалось назад. Теперь сервер говорит это прямо.
            baseWords = mutableSetOf()
            val alreadyScored = meta.current_scored
                ?: (meta.correct_count + meta.incorrect_count > meta.result_history.size)
            if (alreadyScored && meta.word_id.isNotEmpty()) baseWords.add(meta.word_id)
            // И на диск: экран могут открыть заново уже без связи.
            sessionProgress = sessionProgressOf(card)
            OfflineCache.saveProgress(userId, languageId, baseCorrect, baseWrong, baseHistory,
                session = sessionProgress)
        }
        val barTotal = meta.session_total?.takeIf { it > 0 }
        binding.tvBadge.visibility = View.GONE  // badge now lives inside cardContent
        binding.divider.visibility = View.VISIBLE  // экран завершения его прячет

        // Restart notice above card
        if (!card.restart_notice.isNullOrEmpty()) {
            showNotice(binding.restartNotice, binding.tvRestartNotice, binding.linkRestartNow,
                       card.restart_notice, phrase = "перезапустить сессию")
        } else {
            binding.restartNotice.visibility = View.GONE
        }

        // Main content — header row (word number + badge) then content items
        binding.cardContent.removeAllViews()

        // Header row: word number left, badge right
        val headerRow = LinearLayout(this)
        headerRow.orientation = LinearLayout.HORIZONTAL
        headerRow.layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)

        // Left column: word number + session position
        val leftCol = LinearLayout(this)
        leftCol.orientation = LinearLayout.VERTICAL
        leftCol.layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)

        var headerHasContent = false
        meta.word_number?.let { n ->
            val numText = buildString {
                append("Слово номер: ")
                append(n)
                meta.words_studied.takeIf { it > 0 }?.let { append(" / $it") }
                meta.total_words.takeIf   { it > 0 }?.let { append(" / $it") }
            }
            val tvNum = TextView(this)
            val span = android.text.SpannableString(numText)
            val numStart = "Слово номер: ".length
            span.setSpan(android.text.style.StyleSpan(android.graphics.Typeface.BOLD),
                numStart, numText.length, android.text.Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            tvNum.text = span
            tvNum.textSize = 14f
            tvNum.setTextColor(Color.parseColor("#888888"))
            leftCol.addView(tvNum)

            when {
                meta.is_new_word && meta.new_word_label.isNotEmpty() -> {
                    val tvNew = TextView(this)
                    tvNew.text = meta.new_word_label
                    tvNew.textSize = 14f
                    tvNew.setTextColor(Color.parseColor("#aaaaaa"))
                    leftCol.addView(tvNew)
                }
                meta.show_session_counter && meta.session_counter_text.isNotEmpty() -> {
                    val tvSess = TextView(this)
                    tvSess.text = meta.session_counter_text
                    tvSess.textSize = 14f
                    tvSess.setTextColor(Color.parseColor("#aaaaaa"))
                    leftCol.addView(tvSess)
                }
            }
            headerHasContent = true
        }
        headerRow.addView(leftCol)

        // Right column: 2 badges (current state + new state after answer)
        val badge = meta.score_badge
        if (badge != null) {
            val badgeCol = LinearLayout(this)
            badgeCol.orientation = LinearLayout.VERTICAL
            badgeCol.gravity = Gravity.END
            val badgeColLp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
            badgeColLp.gravity = Gravity.CENTER_VERTICAL
            badgeCol.layoutParams = badgeColLp

            fun makeBadge(text: String, colorHex: String): TextView {
                val tv = TextView(this)
                tv.text = text
                tv.textSize = 11f
                tv.setTextColor(Color.WHITE)
                tv.setPadding(dpToPx(6), dpToPx(3), dpToPx(6), dpToPx(3))
                val bg = GradientDrawable()
                bg.cornerRadius = dpToPx(4).toFloat()
                bg.setColor(Color.parseColor(colorHex))
                tv.background = bg
                val lp = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                lp.gravity = Gravity.END
                tv.layoutParams = lp
                return tv
            }

            fun badgeColor(variant: String?) = when (variant) {
                "success" -> "#28a745"
                "danger"  -> "#f0a0a0"
                else      -> "#6c757d"
            }

            badgeCol.addView(makeBadge(badge.text, badgeColor(badge.variant)))

            if (!badge.new_next_date.isNullOrEmpty()) {
                val badge2Text = "след. ${badge.new_next_date}" +
                    if (badge.new_interval != null) " — ${badge.new_interval}д" else ""
                val tvB2 = makeBadge(badge2Text, badgeColor(badge.new_variant ?: badge.variant))
                val lp2 = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                lp2.topMargin = dpToPx(3)
                tvB2.layoutParams = lp2
                badgeCol.addView(tvB2)
            } else if (!badge.next_date.isNullOrEmpty()) {
                val tvDate = TextView(this)
                tvDate.text = "след. ${badge.next_date}"
                tvDate.textSize = 10f
                tvDate.setTextColor(Color.parseColor("#888888"))
                tvDate.gravity = Gravity.END
                val lpDate = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                lpDate.topMargin = dpToPx(2)
                tvDate.layoutParams = lpDate
                badgeCol.addView(tvDate)
            }
            headerRow.addView(badgeCol)
            headerHasContent = true
        }

        if (headerHasContent) {
            val lp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
            lp.bottomMargin = dpToPx(8)
            headerRow.layoutParams = lp
            binding.cardContent.addView(headerRow)
        }

        for (item in card.content) {
            when (item.type) {
                "foreign"       -> addForeignWord(item)
                "translation"   -> addText(item.text, 22f, false, Gravity.CENTER)
                "transcription" -> addText(item.text, 22f, false, Gravity.CENTER, "#666666")
                "label"         -> addText(item.text, 13f, false, Gravity.START, "#888888")
                "hint"          -> addText(item.text, 13f, false, Gravity.START, "#888888")
                "notice"        -> addNotice(item.text, item.variant)
            }
        }

        // Sounds
        releasePlayers()
        binding.soundsRow.removeAllViews()
        if (card.sounds.isNotEmpty()) {
            val preparedFlags = BooleanArray(card.sounds.size) { false }
            card.sounds.forEachIndexed { i, soundPath ->
                // Сначала кеш, потом сеть — общее правило на всех, кто заводит
                // MediaPlayer. Кнопки карточки когда-то тянули звук по сети
                // всегда, поэтому офлайн молчали при скачанных файлах.
                val url = AudioCache.sourceFor(soundPath)
                val player = MediaPlayer()
                player.setAudioAttributes(
                    AudioAttributes.Builder()
                        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .build()
                )
                player.setOnPreparedListener { preparedFlags[i] = true }
                try { player.setDataSource(url) } catch (_: Exception) {}
                player.prepareAsync()
                players.add(player)

                val btn = MaterialButton(this)
                btn.text = if (card.sounds.size > 1) "🔊 ${i + 1}" else "🔊"
                btn.setOnClickListener {
                    if (!preparedFlags[i]) {
                        Toast.makeText(this, "Звук ещё загружается…", Toast.LENGTH_SHORT).show()
                        return@setOnClickListener
                    }
                    stopPlayback()
                    try {
                        player.seekTo(0); player.start(); activePlayer = player
                    } catch (_: Exception) {
                        Toast.makeText(this, "Звук недоступен", Toast.LENGTH_SHORT).show()
                    }
                }
                btn.layoutParams = soundButtonParams()
                compactSoundButton(btn)
                binding.soundsRow.addView(btn)
            }

            // "Play all" button — plays sounds sequentially
            if (card.sounds.size > 1) {
                val allBtn = MaterialButton(this)
                allBtn.text = "▶ Все"
                allBtn.setOnClickListener {
                    stopPlayback()
                    val mine = playbackGen
                    fun playAt(idx: Int) {
                        if (mine != playbackGen || idx >= players.size) return
                        if (!preparedFlags[idx]) {
                            Toast.makeText(this, "Звуки ещё загружаются…", Toast.LENGTH_SHORT).show()
                            return
                        }
                        val p = players[idx]
                        p.setOnCompletionListener {
                            if (activePlayer === it) activePlayer = null
                            if (mine == playbackGen) playbackHandler.postDelayed({ playAt(idx + 1) }, 350)
                        }
                        try { p.seekTo(0); p.start(); activePlayer = p } catch (_: Exception) {}
                    }
                    playAt(0)
                }
                allBtn.layoutParams = soundButtonParams()
                compactSoundButton(allBtn)
                binding.soundsRow.addView(allBtn)
            }

            binding.soundsRow.visibility = View.VISIBLE
        } else {
            binding.soundsRow.visibility = View.GONE
        }

        // Action buttons / pick mode options
        binding.buttonRow.removeAllViews()
        val pickOptions = card.pick_options
        // Кнопка запрета комбинации рисуется отдельной строкой ниже, поэтому в
        // общий ряд она попасть не должна — иначе появилась бы дважды.
        val mainButtons = card.buttons.filter { it.id != "ban_pair" }
        // Какой звуковой вариант уже прослушали. Кнопки одинаковые, звук
        // отзвучал и не оставил следа — без отметки после второго-третьего
        // прослушивания уже не вспомнить, что где.
        listenButtons.clear()
        playedSoundOption = null
        playingSoundOption = null
        val soundGroups = mutableListOf<SoundGroup>()
        if (pickOptions != null && !card.show_answer) {
            // Pick mode: show option buttons vertically
            binding.buttonRow.orientation = LinearLayout.VERTICAL
            val targetModality = pickOptions.target_modality
            pickOptions.options.forEachIndexed { i, opt ->
                if (targetModality == "sound") {
                    // Separate "listen" (plays all sound variants) from "select"
                    val row = LinearLayout(this)
                    row.orientation = LinearLayout.HORIZONTAL

                    val listenBtn = MaterialButton(this)
                    listenBtn.text = "🔊 ▶ ${i + 1}"
                    listenBtn.textSize = 15f
                    listenBtn.setPadding(16, 20, 16, 20)
                    listenBtn.setBackgroundColor(ContextCompat.getColor(this, android.R.color.white))
                    listenBtn.setTextColor(ContextCompat.getColor(this, R.color.btnSecondary))
                    listenBtn.strokeColor = ContextCompat.getColorStateList(this, R.color.btnSecondary)
                    listenBtn.strokeWidth = 2
                    val soundPaths = opt.target_text.split("|").filter { it.isNotBlank() }
                    listenButtons.add(listenBtn)
                    soundGroups.add(SoundGroup(i, soundPaths))
                    listenBtn.setOnClickListener {
                        playedSoundOption = i
                        markPlayedOption()
                        playGroups(listOf(SoundGroup(i, soundPaths)))
                    }
                    val listenLp = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                    listenLp.marginEnd = dpToPx(4)
                    listenBtn.layoutParams = listenLp
                    row.addView(listenBtn)

                    val selectBtn = MaterialButton(this)
                    selectBtn.text = "Выбрать ${i + 1}"
                    selectBtn.textSize = 17f
                    selectBtn.setPadding(16, 20, 16, 20)
                    selectBtn.setBackgroundColor(ContextCompat.getColor(this, android.R.color.white))
                    selectBtn.setTextColor(ContextCompat.getColor(this, R.color.btnPrimary))
                    selectBtn.strokeColor = ContextCompat.getColorStateList(this, R.color.btnPrimary)
                    selectBtn.strokeWidth = 2
                    selectBtn.setOnClickListener {
                        if (renderGeneration == cardRenderGeneration) onPickAnswer(opt.word_id)
                    }
                    val selectLp = LinearLayout.LayoutParams(
                        0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                    selectBtn.layoutParams = selectLp
                    row.addView(selectBtn)

                    val rowLp = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                    rowLp.bottomMargin = dpToPx(4)
                    row.layoutParams = rowLp
                    binding.buttonRow.addView(row)
                } else {
                    val b = MaterialButton(this)
                    b.text = opt.target_text
                    b.textSize = 17f
                    b.isSingleLine = false
                    b.maxLines = 4
                    b.setPadding(16, 20, 16, 20)
                    b.setBackgroundColor(ContextCompat.getColor(this, android.R.color.white))
                    b.setTextColor(ContextCompat.getColor(this, R.color.btnPrimary))
                    b.strokeColor = ContextCompat.getColorStateList(this, R.color.btnPrimary)
                    b.strokeWidth = 2
                    b.setOnClickListener {
                        if (renderGeneration == cardRenderGeneration) onPickAnswer(opt.word_id)
                    }
                    val lp = LinearLayout.LayoutParams(
                        LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
                    lp.bottomMargin = dpToPx(4)
                    b.layoutParams = lp
                    binding.buttonRow.addView(b)
                }
            }
            // «▶ Все» — проиграть варианты подряд, по порядку.
            //
            // Кнопок прослушивания столько же, сколько вариантов, и чтобы
            // сравнить их между собой, приходилось жать каждую по очереди,
            // удерживая предыдущую в памяти на слух. Одна кнопка проигрывает
            // все, подсвечивая тот, что звучит сейчас.
            val playAll = if (soundGroups.size > 1) {
                MaterialButton(this).apply {
                    text = "▶ Все"
                    textSize = 15f
                    setPadding(16, 20, 16, 20)
                    setBackgroundColor(ContextCompat.getColor(
                        this@StudyActivity, android.R.color.white))
                    setTextColor(ContextCompat.getColor(this@StudyActivity, R.color.btnSecondary))
                    strokeColor = ContextCompat.getColorStateList(
                        this@StudyActivity, R.color.btnSecondary)
                    strokeWidth = 2
                    setOnClickListener {
                        // Снимаем отметку «прослушан»: она отвечает на вопрос
                        // «что я слушал отдельно», а после проигрывания всех
                        // подряд ответа нет — слушали всё. Иначе на экране
                        // горят две подсветки сразу: бегущая «звучит сейчас» и
                        // застрявшая от прошлого одиночного нажатия, и какая
                        // из них про что — не понять.
                        playedSoundOption = null
                        markPlayedOption()
                        playGroups(soundGroups)
                    }
                }
            } else null

            // Кнопки под вариантами приходят из card.buttons. Раньше «Не знаю»
            // была зашита прямо здесь, а весь card.buttons в пик-режиме не
            // читался — вместе с ним пропадала «Пропускать», и настройка
            // show_skip_button тут молча не работала.
            val cardButtons = card.buttons.map { makeCardButton(it) }
            if (playAll != null && cardButtons.isNotEmpty()) {
                // «Все» встаёт в один ряд с «Не знаю»: обе про вопрос целиком,
                // а не про отдельный вариант, — и ряд вариантов на них
                // заканчивается, вместо того чтобы продолжаться ещё одной
                // кнопкой, похожей на вариант.
                val row = LinearLayout(this)
                row.orientation = LinearLayout.HORIZONTAL
                playAll.layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { marginEnd = dpToPx(4) }
                row.addView(playAll)
                cardButtons.first().layoutParams = LinearLayout.LayoutParams(
                    0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
                row.addView(cardButtons.first())
                row.layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { bottomMargin = dpToPx(4) }
                binding.buttonRow.addView(row)
                cardButtons.drop(1).forEach { binding.buttonRow.addView(it) }
            } else {
                playAll?.let { binding.buttonRow.addView(it) }
                cardButtons.forEach { binding.buttonRow.addView(it) }
            }
        } else if (mainButtons.size >= 3) {
            binding.buttonRow.orientation = LinearLayout.VERTICAL
            val row1 = buildButtonRow(mainButtons.take(2))
            val row2 = buildButtonRow(mainButtons.drop(2))
            val row2lp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
            row2lp.topMargin = dpToPx(4)
            row2.layoutParams = row2lp
            binding.buttonRow.addView(row1)
            binding.buttonRow.addView(row2)
        } else {
            binding.buttonRow.orientation = LinearLayout.HORIZONTAL
            val weight = 1f / mainButtons.size.coerceAtLeast(1)
            for (btn in mainButtons) {
                val b = makeCardButton(btn)
                val lp = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, weight)
                lp.marginStart = 4; lp.marginEnd = 4
                b.layoutParams = lp
                binding.buttonRow.addView(b)
            }
        }

        // Hint management button
        val wordId = meta.word_id
        val hintsEnabled = meta.hint_enabled_types.isNotEmpty()
        if (card.show_answer && wordId.isNotBlank() && hintsEnabled) {
            binding.btnHints.visibility = View.VISIBLE
            binding.btnHints.setOnClickListener {
                startActivity(Intent(this, HintsActivity::class.java).apply {
                    putExtra("user_id", userId)
                    putExtra("word_id", wordId)
                    putExtra("language_id", languageId)
                    putStringArrayListExtra("enabled_types",
                        ArrayList(meta.hint_enabled_types))
                })
            }
        } else {
            binding.btnHints.visibility = View.GONE
        }

        // Запрет комбинации — отдельной строкой под основными кнопками: она
        // шире и другого цвета, это осознанная вёрстка. Но КОГДА её показывать,
        // решает card_builder, а не экран: кнопка приходит в buttons[] с
        // id="ban_pair", и правило лежит в одном месте на все три клиента.
        val banBtn0 = card.buttons.firstOrNull { it.id == "ban_pair" }
        val lastWrongId = banBtn0?.bad_word_id
        binding.banButtonRow.removeAllViews()
        if (!lastWrongId.isNullOrEmpty()) {
            val banBtn = MaterialButton(this)
            banBtn.text = banBtn0?.text ?: "🚫 Не показывать такую комбинацию"
            banBtn.textSize = 13f
            banBtn.setPadding(16, 14, 16, 14)
            banBtn.setBackgroundColor(ContextCompat.getColor(this, android.R.color.transparent))
            banBtn.setTextColor(Color.parseColor("#e6a817"))
            banBtn.strokeColor = android.content.res.ColorStateList.valueOf(Color.parseColor("#e6a817"))
            banBtn.strokeWidth = 2
            banBtn.setOnClickListener { onAddForbiddenPair(lastWrongId) }
            banBtn.layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
            binding.banButtonRow.addView(banBtn)
            binding.banButtonRow.visibility = View.VISIBLE
        } else {
            binding.banButtonRow.visibility = View.GONE
        }

        // Pick mode result banner
        val pickResult = lastPickAnswerResult
        if (card.show_answer && pickResult != null) {
            // «Не знал» — не ошибка, и цвет у него не красный: человек не
            // промахнулся, а сказал правду о себе. Красным остаётся только
            // промах — выбранный и неверный вариант.
            binding.tvPickResult.text = when (pickResult) {
                PickOutcome.CORRECT -> "✓  Правильно!"
                PickOutcome.WRONG -> "✗  Неверно"
                PickOutcome.DONT_KNOW -> "？  Не знал"
            }
            val bgColor = when (pickResult) {
                PickOutcome.CORRECT -> Color.parseColor("#E8F5E9")
                PickOutcome.WRONG -> Color.parseColor("#FFEBEE")
                PickOutcome.DONT_KNOW -> Color.parseColor("#FFF3CD")
            }
            val textColor = when (pickResult) {
                PickOutcome.CORRECT -> Color.parseColor("#2E7D32")
                PickOutcome.WRONG -> Color.parseColor("#C62828")
                PickOutcome.DONT_KNOW -> Color.parseColor("#856404")
            }
            binding.tvPickResult.setBackgroundColor(bgColor)
            binding.tvPickResult.setTextColor(textColor)
            binding.tvPickResult.visibility = View.VISIBLE
        } else {
            binding.tvPickResult.visibility = View.GONE
            if (!card.show_answer) lastPickAnswerResult = null
        }

        // Segmented progress bars (like web: two thin rows of segments per word)
        if (barTotal != null) {
            binding.progressArea.visibility = View.VISIBLE
            binding.progressArea.removeAllViews()

            binding.progressArea.addView(buildSegmentBar(
                meta.result_history, "know", "#28a745", "#e9ecef", "#adb5bd",
                barTotal, meta.pending_result, "know", roundTop = true
            ))
            val gap = View(this)
            gap.layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dpToPx(2))
            binding.progressArea.addView(gap)
            binding.progressArea.addView(buildSegmentBar(
                meta.result_history, "dont_know", "#dc3545", "#e9ecef", "#adb5bd",
                barTotal, meta.pending_result, "dont_know", roundTop = false
            ))

            // Counts row
            val countsRow = LinearLayout(this)
            countsRow.orientation = LinearLayout.HORIZONTAL
            val countsLp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT)
            countsLp.topMargin = dpToPx(4)
            countsRow.layoutParams = countsLp

            val leftCol = LinearLayout(this)
            leftCol.orientation = LinearLayout.VERTICAL
            leftCol.layoutParams = LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f)

            val tvCorrect = TextView(this)
            tvCorrect.text = correct(meta.correct_count)
            tvCorrect.textSize = 12f
            tvCorrect.setTextColor(Color.parseColor("#28a745"))
            leftCol.addView(tvCorrect)

            val tvIncorrect = TextView(this)
            tvIncorrect.text = mistakes(meta.incorrect_count)
            tvIncorrect.textSize = 12f
            tvIncorrect.setTextColor(Color.parseColor("#dc3545"))
            leftCol.addView(tvIncorrect)

            countsRow.addView(leftCol)

            val tvDone = TextView(this)
            val done = meta.correct_count + meta.incorrect_count
            tvDone.text = "готово $done из $barTotal"
            tvDone.textSize = 12f
            tvDone.setTextColor(Color.parseColor("#666666"))
            tvDone.gravity = Gravity.END or Gravity.BOTTOM
            countsRow.addView(tvDone)

            binding.progressArea.addView(countsRow)
        } else {
            binding.progressArea.visibility = View.GONE
        }

        // bigWordArea is no longer standalone — big_word is shown in extraCardsArea
        binding.bigWordArea.visibility = View.GONE
        // Ссылка на крупное слово живёт ровно одну карточку: без сброса значок
        // новой карточки менял бы текст в виде предыдущей.
        bigWordView = null
        bigWordSimple = ""
        bigWordFull = ""

        // Extra content — web order: radicals → references → tones; one card per group
        // big_word gets its own card at the top
        binding.extraCardsArea.removeAllViews()
        val extraOrdered = run {
            // Группы тегов идут последними: это самый длинный блок (числительные
            // — 21 строка), и выше он отодвигал бы огласовки с однокоренными за
            // нижний край экрана.
            val groupOrder = listOf("radicals", "references", "tones", "tags")
            val byGroup = card.extra_content.groupBy { it.group ?: "" }
            val sorted = groupOrder.flatMap { byGroup[it] ?: emptyList() }
            val rest = card.extra_content.filter { (it.group ?: "") !in groupOrder }
            sorted + rest
        }
        val bw = card.big_word
        val hasBigWord = bw != null && bw.word.isNotEmpty()

        if (hasBigWord) {
            val cardView = MaterialCardView(this)
            cardView.layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dpToPx(8) }
            val inner = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dpToPx(16), dpToPx(16), dpToPx(16), dpToPx(16))
            }
            val tvBig = TextView(this)
            tvBig.text = bw!!.word
            tvBig.textSize = 96f
            tvBig.setTypeface(null, android.graphics.Typeface.BOLD)
            tvBig.gravity = Gravity.CENTER
            inner.addView(tvBig)
            // Значок переключения стоит у обычного написания выше; крупное
            // слово — то же самое, и менять его надо тем же нажатием, иначе на
            // одном экране окажутся две разные записи одного слова.
            bigWordView = tvBig
            bigWordSimple = bw.word_simple.ifEmpty { bw.word }
            bigWordFull = bw.word_full.ifEmpty { bw.word }
            if (bw.transcription.isNotEmpty()) {
                val tvTr = TextView(this)
                tvTr.text = "[${bw.transcription}]"
                tvTr.textSize = 24f
                tvTr.setTextColor(Color.parseColor("#666666"))
                tvTr.gravity = Gravity.CENTER
                inner.addView(tvTr)
            }
            cardView.addView(inner)
            makeZoomable(cardView)
            binding.extraCardsArea.addView(cardView)
        }

        val grouped = linkedMapOf<String, MutableList<com.langbot.app.network.ExtraContentItem>>()
        for (item in extraOrdered) {
            val g = item.group ?: ""
            grouped.getOrPut(g) { mutableListOf() }.add(item)
        }
        for ((_, items) in grouped) {
            val cardView = MaterialCardView(this)
            cardView.layoutParams = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply { bottomMargin = dpToPx(8) }
            val inner = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dpToPx(16), dpToPx(16), dpToPx(16), dpToPx(16))
            }
            for (item in items) {
                when (item.type) {
                    "label" -> {
                        val tv = TextView(this)
                        tv.text = item.text
                        tv.textSize = 12f
                        tv.setTextColor(Color.parseColor("#888888"))
                        inner.addView(tv)
                    }
                    "tag_group" -> {
                        // Четыре колонки: номер в частотном словаре, перевод,
                        // транскрипция, само слово. Строка текущего слова
                        // подсвечена — иначе в списке из двадцати одного
                        // числительного своё не найти.
                        addTagTable(inner, item.rows ?: emptyList())
                    }
                    "reading" -> {
                        // Четыре колонки лесенкой, как просил владелец: номер,
                        // текст и транскрипция в первой строке, перевод — во
                        // второй, в третьей колонке. Узкая колонка переносит
                        // предложение на несколько строк — для разглядывания
                        // есть увеличение по нажатию, оно наводится как раз на
                        // текст и перевод.
                        addReadingTable(inner, item.rows ?: emptyList())
                    }
                    "extra" -> {
                        val rows = item.rows
                        if (item.group != "radicals" && !rows.isNullOrEmpty()) {
                            // Таблица. Задать направление абзацу мало: иврит и
                            // русский идут одной строкой, и колонки не
                            // выстраиваются, а весь блок уезжает вправо по
                            // первому сильному символу. С колонками выравнивание
                            // становится свойством вёрстки, а не догадкой.
                            addExtraTable(inner, item.header_foreign, item.header_ru, item.header, rows)
                        } else {
                            // Радикалы (моноширинный столбик) и старые
                            // офлайн-партии, где разобранных строк ещё нет.
                            val tv = TextView(this)
                            if (item.group == "radicals") {
                                tv.text = item.text
                                tv.typeface = android.graphics.Typeface.MONOSPACE
                            } else {
                                val htmlText = item.text.replace("\n", "<br>")
                                tv.text = android.text.Html.fromHtml(
                                    htmlText, android.text.Html.FROM_HTML_MODE_COMPACT)
                            }
                            tv.textSize = 15f
                            tv.textDirection = View.TEXT_DIRECTION_LTR
                            tv.textAlignment = View.TEXT_ALIGNMENT_VIEW_START
                            val lp = LinearLayout.LayoutParams(
                                LinearLayout.LayoutParams.MATCH_PARENT,
                                LinearLayout.LayoutParams.WRAP_CONTENT)
                            lp.topMargin = dpToPx(4)
                            tv.layoutParams = lp
                            inner.addView(tv)
                        }
                    }
                }
            }
            cardView.addView(inner)
            makeZoomable(cardView)
            binding.extraCardsArea.addView(cardView)
        }

        binding.extraCardsArea.visibility =
            if (binding.extraCardsArea.childCount > 0) View.VISIBLE else View.GONE
    }

    // ── Button click handler ────────────────────────────────────────────────────

    private fun onButtonClick(btn: CardButton) {
        ++studyGeneration
        // «Не знаю» в пик-режиме — это pick_answer с dont_know, а не show_answer:
        // ответ засчитывается как незнание, и показывается баннер результата.
        // Путь тот же, что у выбора варианта, включая офлайн-ветку.
        if (btn.id == "pick_dont_know") { onPickAnswer("dont_know"); return }
        if (useLocalStudy()) { handleOfflineAction(btn); return }
        val sid = sessionId ?: return
        val generation = studyGeneration
        val btnId = btn.id
        val rating = btn.rating
        lastPickAnswerResult = null
        setLoading(true)
        lifecycleScope.launch {
            try {
                // Быстрый провал с эскалацией: первая попытка короткая, дальше
                // таймаут растёт. Пока идут попытки — пользователь видит статус,
                // а не замерший экран.
                // Незнакомая кнопка — сети не касаемся вовсе.
                if (btnId !in setOf("know", "show_answer", "rate", "reconsider", "toggle_skip")) {
                    return@launch
                }
                val resp = NetworkRetry.call(onStatus = { if (generation == studyGeneration) showConnectionStatus(it) },
                                              attempts = ANSWER_ATTEMPTS) { api ->
                    when (btnId) {
                        "know"        -> api.knowWord(sid)
                        "show_answer" -> api.showAnswer(sid)
                        "rate"        -> api.rateWord(sid, RateRequest(rating ?: "dont_know"))
                        "reconsider"  -> api.reconsider(sid)
                        else          -> api.toggleSkip(sid)
                    }
                }
                if (generation != studyGeneration) return@launch
                clearConnectionStatus()

                if (resp == null) {
                    // Сервер недостижим — работаем из кеша, действие применяем локально.
                    // На ветке SAME_WORD рисует handleOfflineAction, поэтому сюда
                    // промежуточный кадр не нужен; на остальных рисовать некому.
                    when (enterOfflineFromStore(render = false)) {
                        OfflineEntry.SAME_WORD  -> handleOfflineAction(btn)
                        OfflineEntry.OTHER_WORD -> {
                            renderOfflineCurrent(showAnswer = false)
                            warnOfflineWordMissing()
                        }
                        OfflineEntry.NO_BUNDLE  ->
                            showError("Нет сети и нет сохранённой сессии для офлайн-работы")
                    }
                    return@launch
                }

                val body = resp.body() ?: return@launch
                if (body.batch_exhausted) {
                    val batchSid = body.session_id ?: sid
                    val batch = BLSClient.api.nextBatch(batchSid)
                    if (generation != studyGeneration) return@launch
                    val batchBody = batch.body()
                    if (batchBody?.loaded == true || batchBody?.card != null) {
                        handleResponse(batchBody)
                        return@launch
                    }
                    if (!batch.isSuccessful) {
                        // Сессии на сервере нет — BLS держит их в памяти, и любой
                        // его перезапуск их стирает. Это не «на сегодня всё»:
                        // начинаем сессию заново, сервер наберёт слова сам.
                        loadSession()
                        return@launch
                    }
                    // Слов больше нет на самом деле — сервер ответил успешно и пусто.
                    handleResponse(batchBody ?: body)
                    return@launch
                }
                handleResponse(body)
                flushOutboxInBackground()
            } catch (e: Exception) {
                if (generation != studyGeneration) return@launch
                // Network dropped — switch to the cached bundle and apply this action locally.
                when (enterOfflineFromStore(render = false)) {
                    OfflineEntry.SAME_WORD  -> handleOfflineAction(btn)
                    OfflineEntry.OTHER_WORD -> {
                        renderOfflineCurrent(showAnswer = false)
                        warnOfflineWordMissing()
                    }
                    OfflineEntry.NO_BUNDLE  -> Toast.makeText(
                        this@StudyActivity,
                        "[${e.javaClass.simpleName}] ${e.message}", Toast.LENGTH_SHORT).show()
                }
            } finally {
                if (generation == studyGeneration) setLoading(false)
            }
        }
    }

    /**
     * Оборвать текущее воспроизведение.
     *
     * Плееры карточки переиспользуются между нажатиями, поэтому им pause+seek:
     * stop() перевёл бы их в состояние Stopped и потребовал повторной подготовки.
     * Одноразовые плееры цепочки, наоборот, освобождаем — они могут быть ещё в
     * состоянии Preparing, где pause() бросает, а release() безопасен всегда.
     */
    private fun stopPlayback() {
        playbackGen++
        playbackHandler.removeCallbacksAndMessages(null)
        markPlayingOption(null)
        val p = activePlayer ?: return
        activePlayer = null
        if (players.contains(p)) {
            try { if (p.isPlaying) p.pause(); p.seekTo(0) } catch (_: Exception) {}
        } else {
            try { p.release() } catch (_: Exception) {}
        }
    }

    /** Чьи это звуки и какие файлы: номер варианта пик-режима или null. */
    private data class SoundGroup(val option: Int?, val paths: List<String>)

    /** Play a list of sound paths sequentially, with a short pause between them. */
    private fun playSoundSequence(paths: List<String>) =
        playGroups(listOf(SoundGroup(null, paths)))

    /**
     * Кнопки ряда звуков делят его поровну.
     *
     * С четвёртым голосом (Piper noa, 21.11.2026) кнопки по своей ширине —
     * у MaterialButton она не меньше 88dp — уже не помещались: «▶ Все»
     * сплющивалась у края в полоску в 22 пикселя.
     */
    private fun soundButtonParams() = LinearLayout.LayoutParams(
        0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f).apply {
        marginStart = dpToPx(2)
        marginEnd = dpToPx(2)
    }

    private fun compactSoundButton(btn: MaterialButton) {
        btn.minWidth = 0
        btn.minimumWidth = 0
        btn.maxLines = 1
        btn.setPadding(dpToPx(4), btn.paddingTop, dpToPx(4), btn.paddingBottom)
    }

    /**
     * Озвучка примера для чтения — только при связи.
     *
     * Владелец (21.11.2026): «только при связи». В партию для офлайна эти
     * файлы не качаются (их по пять на слово), поэтому без сети звучать
     * нечему — и вместо тишины говорим об этом прямо.
     */
    private fun playSentence(path: String) {
        stopPlayback()
        lastSentenceSoundForTest = path
        val mine = playbackGen
        val mp = MediaPlayer()
        fun нетСвязи() {
            if (activePlayer === mp) activePlayer = null
            if (mine == playbackGen) Toast.makeText(this,
                "Озвучка примеров — только при связи", Toast.LENGTH_SHORT).show()
        }
        try {
            mp.setDataSource(AudioCache.sourceFor(path))
            mp.setOnPreparedListener { if (mine != playbackGen) it.release() else it.start() }
            mp.setOnCompletionListener {
                it.release()
                if (activePlayer === it) activePlayer = null
            }
            mp.setOnErrorListener { p, _, _ -> p.release(); нетСвязи(); true }
            activePlayer = mp
            mp.prepareAsync()
        } catch (_: Exception) {
            mp.release()
            нетСвязи()
        }
    }

    /**
     * Проиграть подряд несколько вариантов, подсвечивая звучащий.
     *
     * Кнопки прослушивания в пик-режиме неразличимы на вид — «▶ 1», «▶ 2»,
     * «▶ 3», — и при воспроизведении всех подряд было не понять, который
     * сейчас звучит. Поэтому проигрыватель тут один на все группы: он знает,
     * чей файл ставит, и держит подсветку на нужной кнопке.
     */
    private fun playGroups(groups: List<SoundGroup>) {
        val flat = groups.flatMap { g -> g.paths.map { g.option to it } }
        if (flat.isEmpty()) return
        stopPlayback()
        val mine = playbackGen
        var idx = 0
        fun playNext() {
            if (mine != playbackGen) return
            if (idx >= flat.size) { markPlayingOption(null); return }
            val (option, path) = flat[idx]; idx++
            markPlayingOption(option)
            val gap = gapBefore(next = flat.getOrNull(idx)?.first, after = option)
            // Prefer the offline-cached file; fall back to streaming from BLS.
            val source = AudioCache.sourceFor(path)
            val mp = MediaPlayer()
            fun done(released: MediaPlayer) {
                if (activePlayer === released) activePlayer = null
                if (mine == playbackGen) playbackHandler.postDelayed({ playNext() }, gap)
            }
            try {
                mp.setDataSource(source)
                // Подготовка асинхронная: пока она идёт, нас могли уже прервать.
                mp.setOnPreparedListener {
                    if (mine != playbackGen) { it.release() } else { it.start() }
                }
                mp.setOnCompletionListener { it.release(); done(it) }
                mp.setOnErrorListener { p, _, _ -> p.release(); done(p); true }
                activePlayer = mp
                mp.prepareAsync()
            } catch (_: Exception) {
                mp.release()
                if (activePlayer === mp) activePlayer = null
                playNext()
            }
        }
        playNext()
    }

    private fun onPickAnswer(selectedWordId: String) {
        ++studyGeneration
        if (useLocalStudy()) { handleOfflinePick(selectedWordId); return }
        val sid = sessionId ?: return
        val generation = studyGeneration
        setLoading(true)
        lifecycleScope.launch {
            try {
                // Как и в onButtonClick: короткая первая попытка с эскалацией.
                // Общий BLSClient.api — самый терпеливый клиент, и ждать на нём
                // 15 с, чтобы потом всё равно уйти в офлайн, пользователю незачем.
                val resp = NetworkRetry.call(onStatus = { if (generation == studyGeneration) showConnectionStatus(it) },
                                              attempts = ANSWER_ATTEMPTS) { api ->
                    api.pickAnswer(sid, mapOf("selected_word_id" to selectedWordId))
                }
                if (generation != studyGeneration) return@launch
                clearConnectionStatus()
                if (resp == null) {
                    when (enterOfflineFromStore()) {
                        OfflineEntry.SAME_WORD  -> handleOfflinePick(selectedWordId)
                        OfflineEntry.OTHER_WORD -> warnOfflineWordMissing()
                        OfflineEntry.NO_BUNDLE  ->
                            showError("Нет сети и нет сохранённой сессии для офлайн-работы")
                    }
                    return@launch
                }
                val body = resp.body() ?: return@launch
                if (body.batch_exhausted) {
                    lastPickAnswerResult = null
                    val batchSid = body.session_id ?: sid
                    val batch = BLSClient.api.nextBatch(batchSid)
                    if (generation != studyGeneration) return@launch
                    val batchBody = batch.body()
                    if (batchBody?.loaded == true || batchBody?.card != null) {
                        handleResponse(batchBody); return@launch
                    }
                    // Сессии нет (перезапуск BLS) — не «всё», а новая сессия.
                    if (!batch.isSuccessful) { loadSession(); return@launch }
                    handleResponse(batchBody ?: body); return@launch
                }
                lastPickAnswerResult = when {
                    selectedWordId == "dont_know" -> PickOutcome.DONT_KNOW
                    body.card?.last_wrong_distractor_id != null -> PickOutcome.WRONG
                    else -> PickOutcome.CORRECT
                }
                handleResponse(body)
                flushOutboxInBackground()
            } catch (e: Exception) {
                if (generation != studyGeneration) return@launch
                when (enterOfflineFromStore()) {
                    OfflineEntry.SAME_WORD  -> handleOfflinePick(selectedWordId)
                    OfflineEntry.OTHER_WORD -> warnOfflineWordMissing()
                    OfflineEntry.NO_BUNDLE  -> Toast.makeText(
                        this@StudyActivity,
                        "[${e.javaClass.simpleName}] ${e.message}", Toast.LENGTH_SHORT).show()
                }
            } finally {
                if (generation == studyGeneration) setLoading(false)
            }
        }
    }

    private fun onAddForbiddenPair(badWordId: String) {
        if (offline != null) {
            Toast.makeText(this, "Недоступно офлайн", Toast.LENGTH_SHORT).show()
            return
        }
        val sid = sessionId ?: return
        setLoading(true)
        lifecycleScope.launch {
            try {
                // Кнопка в цикле учёбы: ждать на терпеливом клиенте нечего,
                // нужен быстрый провал с эскалацией, как у остальных нажатий.
                val resp = NetworkRetry.call(onStatus = { showConnectionStatus(it) },
                                              attempts = ANSWER_ATTEMPTS) { api ->
                    api.addForbiddenPair(sid, mapOf("bad_word_id" to badWordId))
                }
                clearConnectionStatus()
                if (resp == null) {
                    Toast.makeText(this@StudyActivity, "Нет связи с сервером — не сохранено",
                        Toast.LENGTH_SHORT).show()
                    return@launch
                }
                val body = resp.body() ?: return@launch
                handleResponse(body)
            } catch (e: Exception) {
                Toast.makeText(this@StudyActivity, "[${e.javaClass.simpleName}] ${e.message}", Toast.LENGTH_SHORT).show()
            } finally {
                setLoading(false)
            }
        }
    }

    // ── Helpers ────────────────────────────────────────────────────────────────

    private fun makeCardButton(btn: CardButton): MaterialButton {
        val b = MaterialButton(this)
        b.text = btn.text
        b.textSize = 13f
        b.setPadding(8, 18, 8, 18)
        when (btn.style) {
            "success" -> b.setBackgroundColor(ContextCompat.getColor(this, R.color.btnSuccess))
            "outline-danger" -> {
                b.setBackgroundColor(ContextCompat.getColor(this, android.R.color.transparent))
                b.setTextColor(ContextCompat.getColor(this, R.color.btnDanger))
                b.strokeColor = ContextCompat.getColorStateList(this, R.color.btnDanger)
                b.strokeWidth = 2
            }
            "outline-secondary" -> {
                b.setBackgroundColor(ContextCompat.getColor(this, android.R.color.transparent))
                b.setTextColor(ContextCompat.getColor(this, R.color.btnSecondary))
                b.strokeColor = ContextCompat.getColorStateList(this, R.color.btnSecondary)
                b.strokeWidth = 2
            }
        }
        val renderGeneration = cardRenderGeneration
        b.setOnClickListener {
            if (renderGeneration == cardRenderGeneration) onButtonClick(btn)
        }
        return b
    }

    private fun buildButtonRow(buttons: List<CardButton>): LinearLayout {
        val row = LinearLayout(this)
        row.orientation = LinearLayout.HORIZONTAL
        row.gravity = Gravity.CENTER_VERTICAL
        row.layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        val weight = 1f / buttons.size
        for (btn in buttons) {
            val b = makeCardButton(btn)
            val lp = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.MATCH_PARENT, weight)
            lp.marginStart = 4; lp.marginEnd = 4
            b.layoutParams = lp
            row.addView(b)
        }
        return row
    }

    /**
     * Экран «слова кончились» — отдельное состояние, а не карточка с вынутым
     * содержимым. Прежде здесь пряталось лишь то, что вспомнили, и на экране
     * оставались хвосты прошлой карточки: плашка «✓ Правильно!» последнего
     * ответа в режиме выбора и голый разделитель над пустотой. Прятать надо
     * всё, что renderCard показывает для конкретного слова, — он же всё это
     * и вернёт, когда придёт следующая карточка.
     */
    @VisibleForTesting
    internal fun showAllDone(offline: Boolean = false) {
        ++cardRenderGeneration
        currentCard = null
        binding.tvBadge.visibility = View.GONE
        binding.restartNotice.visibility = View.GONE
        binding.progressArea.visibility = View.GONE
        binding.bigWordArea.visibility = View.GONE
        binding.soundsRow.visibility = View.GONE
        binding.btnHints.visibility = View.GONE
        binding.extraCardsArea.visibility = View.GONE
        binding.tvPickResult.visibility = View.GONE
        binding.banButtonRow.visibility = View.GONE
        binding.divider.visibility = View.GONE
        binding.buttonRow.removeAllViews()
        binding.banButtonRow.removeAllViews()
        binding.cardContent.removeAllViews()
        lastPickAnswerResult = null
        if (offline) {
            // Без сети «на сегодня всё» знать нельзя: кончилась лишь скачанная
            // партия. Прежде здесь крупно писалось «всё повторено», а строкой
            // ниже — «подключитесь, чтобы продолжить»: одно опровергало другое.
            addText("📴", 48f, false, Gravity.CENTER)
            addText("Офлайн-партия пройдена", 20f, true, Gravity.CENTER)
            addText("Подключитесь к сети — появятся следующие слова, а результаты отправятся.",
                14f, false, Gravity.CENTER, "#888888")
        } else {
            addText("✅", 48f, false, Gravity.CENTER)
            addText("На сегодня всё повторено!", 20f, true, Gravity.CENTER)
            addText("Следующие слова появятся по расписанию.", 14f, false, Gravity.CENTER, "#888888")
        }
    }

    private fun showError(msg: String) {
        binding.cardContent.removeAllViews()
        addText(msg, 14f, false, Gravity.CENTER, "#D32F2F")
    }

    /**
     * Слово на иностранном и — если форм две — значок переключения рядом.
     *
     * Владелец: «реальные тексты без огласовок, нужен промежуточный этап,
     * когда огласовка включается по простому нажатию, без лишних скроллов и
     * переходов на другой экран». Поэтому переключение здесь же, на карточке,
     * и ничего не запрашивает у сервера: обе формы уже пришли, значит это
     * работает и офлайн.
     *
     * Почему значок, а не нажатие на само слово. Нажатие по блоку карточки уже
     * занято увеличением (makeZoomable -> openCardZoom), и отнимать привычный
     * жест ради новой возможности — плохой размен. Значка раньше не было, он
     * ничего не отнимает.
     *
     * Когда вторая форма не пришла (английский, да и любое слово без
     * огласовки) — значка нет вовсе: кнопка, которая ничего не меняет, хуже
     * её отсутствия.
     */
    private fun addForeignWord(item: com.langbot.app.network.CardItem) {
        val простая = item.text_simple?.trim().orEmpty()
        val полная = item.text_full?.trim().orEmpty()
        if (простая.isEmpty() || полная.isEmpty() || простая == полная) {
            addText(item.text, 44f, true, Gravity.CENTER)
            return
        }

        val строка = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER
        }
        var упрощённое = item.simplified_first
        val tv = TextView(this)
        tv.text = if (упрощённое) простая else полная
        tv.textSize = 44f
        tv.setTypeface(null, android.graphics.Typeface.BOLD)
        tv.gravity = Gravity.CENTER
        tv.layoutParams = LinearLayout.LayoutParams(
            0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)

        val значок = TextView(this)
        значок.text = "🔤"
        значок.textSize = 20f
        значок.setPadding(dpToPx(8), dpToPx(8), dpToPx(8), dpToPx(8))
        значок.contentDescription = "Переключить огласовку"
        значок.setOnClickListener {
            упрощённое = !упрощённое
            tv.text = if (упрощённое) простая else полная
            // Крупное написание — то же слово, и ехать должно вместе с ним.
            bigWordView?.text = if (упрощённое) bigWordSimple else bigWordFull
        }
        // Пустышка слева той же ширины, что значок справа. Без неё слово
        // съезжает влево ровно на ширину значка: оно центрируется в остатке
        // строки, а не в строке. На снимке это было видно сразу.
        //
        // Высота у пустышки НОЛЬ, а не WRAP_CONTENT. Голый View с WRAP_CONTENT
        // при ограничении «не больше N» берёт ровно N (View.getDefaultSize).
        // На лицевой стороне содержимое короче экрана, прокрутка с
        // fillViewport растягивает колонку — и пустышка забирала всю свободную
        // высоту: слово вставало посреди экрана, кнопки уезжали за край
        // (снимок владельца 09.11.2026). Ширина ей нужна, высота — нет.
        val уравновес = View(this)
        уравновес.layoutParams = LinearLayout.LayoutParams(dpToPx(36), 0)
        строка.addView(уравновес)
        строка.addView(tv)
        строка.addView(значок)
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        lp.bottomMargin = 8
        строка.layoutParams = lp
        binding.cardContent.addView(строка)
    }

    /** Крупное написание: держим ссылку, чтобы значок переключал и его. */
    private var bigWordView: TextView? = null
    private var bigWordSimple: String = ""
    private var bigWordFull: String = ""

    private fun addText(text: String, sizeSp: Float, bold: Boolean, gravity: Int,
                        colorHex: String? = null) {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = sizeSp
        if (bold) tv.setTypeface(null, android.graphics.Typeface.BOLD)
        tv.gravity = gravity
        colorHex?.let { tv.setTextColor(android.graphics.Color.parseColor(it)) }
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        )
        lp.bottomMargin = 8
        tv.layoutParams = lp
        binding.cardContent.addView(tv)
    }

    private fun addNotice(text: String, variant: String?) {
        val tv = TextView(this)
        tv.text = text
        tv.textSize = 13f
        tv.setPadding(16, 10, 16, 10)
        val bgColor = when (variant) {
            "success" -> "#d4edda"
            "danger"  -> "#f8d7da"
            "info"    -> "#d1ecf1"
            else      -> "#e2e3e5"
        }
        val bg = android.graphics.drawable.GradientDrawable()
        bg.cornerRadius = 8f
        bg.setColor(android.graphics.Color.parseColor(bgColor))
        tv.background = bg
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT,
            LinearLayout.LayoutParams.WRAP_CONTENT,
        )
        lp.bottomMargin = 8
        tv.layoutParams = lp
        binding.cardContent.addView(tv)
    }

    private fun buildSegmentBar(
        history: List<String>, matchValue: String,
        activeColor: String, inactiveColor: String, bgColor: String,
        total: Int, pendingResult: String?, pendingMatchValue: String,
        roundTop: Boolean,
    ): LinearLayout {
        val bar = LinearLayout(this)
        bar.orientation = LinearLayout.HORIZONTAL
        val bg = GradientDrawable()
        val r = dpToPx(3).toFloat()
        bg.cornerRadii = if (roundTop)
            floatArrayOf(r, r, r, r, 0f, 0f, 0f, 0f)
        else
            floatArrayOf(0f, 0f, 0f, 0f, r, r, r, r)
        bg.setColor(Color.parseColor(bgColor))
        bar.background = bg
        bar.layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, dpToPx(6))
        bar.clipToOutline = true

        val addSeg = { colorHex: String ->
            val seg = View(this)
            seg.setBackgroundColor(Color.parseColor(colorHex))
            seg.layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.MATCH_PARENT, 1f)
            bar.addView(seg)
        }

        for (result in history) addSeg(if (result == matchValue) activeColor else inactiveColor)

        if (pendingResult != null)
            addSeg(if (pendingResult == pendingMatchValue) activeColor else inactiveColor)

        val filled = history.size + (if (pendingResult != null) 1 else 0)
        repeat(total - filled) {
            val seg = View(this)
            seg.setBackgroundColor(Color.TRANSPARENT)
            seg.layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.MATCH_PARENT, 1f)
            bar.addView(seg)
        }
        return bar
    }

    /**
     * Блок огласовок/однокоренных таблицей: иврит в своей колонке, русский в своей.
     *
     * Так выравнивание задаёт вёрстка, а не двунаправленный алгоритм. Раньше это
     * был один TextView со всеми строками, и каждая строка получала направление
     * по первому сильному символу — ивритской букве, — из-за чего весь блок
     * уезжал вправо вместе с русским хвостом. Направление, выставленное на View,
     * этого не исправляло: иврит и русский всё равно шли одной строкой.
     */
    /**
     * Блок огласовок/однокоренных таблицей: иврит в своей колонке, русский в своей.
     *
     * Так выравнивание задаёт вёрстка, а не двунаправленный алгоритм. Раньше это
     * был один TextView со всеми строками, и каждая строка получала направление
     * по первому сильному символу — ивритской букве, — из-за чего весь блок
     * уезжал вправо вместе с русским хвостом. Направление, выставленное на View,
     * этого не исправляло: иврит и русский всё равно шли одной строкой.
     */
    private fun addExtraTable(
        parent: LinearLayout,
        headerForeign: String?,
        headerRu: String?,
        header: String?,
        rows: List<com.langbot.app.network.ExtraRow>,
    ) {
        val table = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutDirection = View.LAYOUT_DIRECTION_LTR
            background = GradientDrawable().apply {
                setStroke(dpToPx(1), Color.parseColor("#d0d0d0"))
                setColor(Color.TRANSPARENT)
            }
        }
        // Заголовок — такая же строка таблицы: он тоже двуязычный и отдельной
        // строкой уезжал вправо по первой ивритской букве.
        if (!headerForeign.isNullOrBlank() || !headerRu.isNullOrBlank()) {
            table.addView(extraTableRow(headerForeign ?: "", headerRu ?: "", "", null,
                                        headerCell = true))
        } else if (!header.isNullOrBlank()) {
            table.addView(extraTableRow(header, "", "", null, headerCell = true))
        }
        for (row in rows) {
            table.addView(extraTableRow(row.foreign, row.ru, row.ipa, row.rank,
                headerCell = row.heading, studied = row.studied))
        }
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        lp.topMargin = dpToPx(4)
        table.layoutParams = lp
        parent.addView(table)
    }

    /** Одна строка таблицы: две ячейки с границами, у каждой своё направление. */
    /** Таблица группы тега: № | перевод | транскрипция | слово. */
    /** Кнопки прослушивания звуковых вариантов, прослушанный и звучащий. */
    private val listenButtons = mutableListOf<MaterialButton>()
    private var playedSoundOption: Int? = null
    private var playingSoundOption: Int? = null

    /**
     * Отметить прослушанный вариант.
     *
     * Кнопки в пик-режиме по звуку неразличимы — «▶ 1», «▶ 2», «▶ 3», — а звук
     * отзвучал и следа не оставил. После второго-третьего прослушивания уже не
     * вспомнить, что именно только что играло. Залитый фон держит ответ на
     * экране, пока варианты не сменятся.
     */
    private fun markPlayedOption() = paintListenButtons()

    /**
     * Отметить вариант, который звучит ПРЯМО СЕЙЧАС.
     *
     * Это другая отметка, чем «прослушан»: та остаётся надолго и отвечает на
     * вопрос «что я уже слушал», а эта живёт ровно столько, сколько играет
     * звук. Без неё кнопка «▶ Все» проигрывала варианты подряд, и уследить, на
     * каком из них ты сейчас, было нельзя.
     */
    private fun markPlayingOption(option: Int?) {
        if (playingSoundOption == option) return
        playingSoundOption = option
        paintListenButtons()
    }

    /** Вид кнопок прослушивания: звучит сейчас / уже слушали / ещё нет. */
    private fun paintListenButtons() {
        listenButtons.forEachIndexed { i, btn ->
            val playing = i == playingSoundOption
            val played = i == playedSoundOption
            val bg = when {
                playing -> R.color.btnPrimary
                played -> R.color.btnSecondary
                else -> android.R.color.white
            }
            btn.setBackgroundColor(ContextCompat.getColor(this, bg))
            btn.setTextColor(ContextCompat.getColor(
                this, if (playing || played) android.R.color.white else R.color.btnSecondary))
            btn.text = when {
                playing -> "🔈 ${i + 1}"
                played -> "🔊 ${i + 1}"
                else -> "🔊 ▶ ${i + 1}"
            }
        }
    }

    /**
     * Примеры для чтения: четыре колонки лесенкой.
     *
     * Владелец (09.11.2026): «надо сделать 4 колонки — как в предыдущих
     * таблицах: номер, на иврите — в 1 строке, на русском — во 2 строке,
     * транскрипция — в 1 строке». До этого колонок было две, иврит и русский
     * шли во всю ширину и прижимались к противоположным краям: глазу каждый
     * раз приходилось перескакивать через весь экран — «читать неудобно».
     *
     * Лесенка: в первой строке номер, текст и транскрипция, во второй — перевод
     * в ТРЕТЬЕЙ колонке. Иврит прижат к правому краю своей колонки, русский —
     * к левому краю своей, то есть оба начинаются от одной линии посередине.
     * Перевод по-прежнему на следующей строке, как владелец просил раньше:
     * не стоит рядом с текстом.
     *
     * Четыре ячейки в строке — ещё и ради увеличения по нажатию. Окно
     * увеличения наводится на вторую и третью колонки таблицы и ищет для
     * этого строку ровно из четырёх ячеек (findTableRow). Двухколоночная
     * таблица такой строки не имела и открывалась в натуральную величину —
     * «по клику таблица не увеличивается».
     *
     * Между строкой текста и строкой перевода проходит горизонтальная линия,
     * как и между остальными строками таблицы. Вертикальные — сквозные.
     *
     * Какая строка какая — по заполненному полю: сервер кладёт текст и
     * транскрипцию (ipa) в одну строку, перевод — в следующую.
     */
    private fun addReadingTable(parent: LinearLayout, rows: List<com.langbot.app.network.ExtraRow>) {
        val table = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutDirection = View.LAYOUT_DIRECTION_LTR
        }
        var i = 0
        while (i < rows.size) {
            val row = rows[i]
            if (row.foreign.isNotBlank()) {
                val перевод = rows.getOrNull(i + 1)
                    ?.takeIf { it.foreign.isBlank() }?.ru.orEmpty()
                table.addView(readingLine(row.marker, row.foreign, "", row.ipa,
                                          top = true, bottom = true, звук = row.sound))
                if (перевод.isNotBlank()) {
                    table.addView(readingLine("", "", перевод, "", top = true, bottom = true))
                    i += 2
                } else {
                    i += 1
                }
            } else {
                // Перевод без текста над ним — так сервер не шлёт, но и терять
                // строку молча незачем.
                if (row.ru.isNotBlank()) {
                    table.addView(readingLine("", "", row.ru, "", top = true, bottom = true))
                }
                i += 1
            }
        }
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        lp.topMargin = dpToPx(4)
        table.layoutParams = lp
        parent.addView(table)
    }

    /**
     * Строка таблицы чтения: четыре ячейки, ширины как у однокоренных.
     *
     * @param top    рисовать ли линию сверху (начало записи)
     * @param bottom рисовать ли линию снизу (конец записи)
     * @param звук   озвучка примера; есть — 🔊 в третьей колонке, нажатие звучит строкой
     */
    private fun readingLine(номер: String, текст: String, перевод: String, ipa: String,
                            top: Boolean, bottom: Boolean, звук: String = ""): LinearLayout {
        val line = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutDirection = View.LAYOUT_DIRECTION_LTR
        }
        val толщина = dpToPx(1)

        fun рамка(): android.graphics.drawable.Drawable {
            val линия = GradientDrawable().apply {
                setStroke(толщина, Color.parseColor("#d0d0d0"))
                setColor(Color.TRANSPARENT)
            }
            // Лишнюю сторону прячем за край ячейки: у GradientDrawable рамка
            // либо со всех сторон, либо никакой.
            return android.graphics.drawable.LayerDrawable(arrayOf(линия)).apply {
                setLayerInset(0, 0, if (top) 0 else -толщина, 0, if (bottom) 0 else -толщина)
            }
        }

        fun cell(text: String, sizeSp: Float, weight: Float, muted: Boolean = false,
                 single: Boolean = false): TextView {
            val tv = TextView(this)
            tv.text = text
            tv.textSize = sizeSp
            if (muted) tv.setTextColor(Color.parseColor("#777777"))
            if (single) {
                tv.maxLines = 1
                tv.ellipsize = android.text.TextUtils.TruncateAt.END
            }
            tv.setPadding(dpToPx(6), dpToPx(4), dpToPx(6), dpToPx(4))
            tv.background = рамка()
            tv.layoutParams = LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.MATCH_PARENT, weight)
            return tv
        }

        val tvНомер = cell(номер, 15f, 1.5f, muted = true, single = true)
        // Текст: направление по первой сильной букве. Жёсткое RTL, как у
        // таблицы огласовок, для английского предложения унесло бы точку в
        // начало строки; здесь текст бывает и ивритский, и английский.
        val tvТекст = cell(текст, 20f, 3f)
        tvТекст.textDirection = View.TEXT_DIRECTION_FIRST_STRONG_LTR
        tvТекст.textAlignment = View.TEXT_ALIGNMENT_TEXT_START
        val tvПеревод = if (звук.isBlank() || перевод.isNotBlank()) cell(перевод, 15f, 3f).apply {
            textDirection = View.TEXT_DIRECTION_LTR
            textAlignment = View.TEXT_ALIGNMENT_VIEW_START
        } else cell("🔊", 24f, 3f).apply {
            // Владелец (29.11.2026): «кнопку звуков — в третью колонку».
            // Раньше 🔊 стоял под номером, а третья колонка строки с текстом
            // пустовала: перевод идёт строкой ниже. Здесь кнопка ещё и попадает
            // в окно увеличения — оно наводится на вторую и третью колонки — и
            // нажимается там (см. SOUND_CELL_TAG в openCardZoom). Ячейка
            // остаётся одной TextView: окно увеличения ищет строку из четырёх.
            gravity = Gravity.CENTER
            contentDescription = "Озвучить пример $номер"
            tag = SOUND_CELL_TAG
            isClickable = true
            setOnClickListener { playSentence(звук) }
        }
        val tvТр = cell(if (ipa.isBlank()) "" else "[$ipa]", 15f, 2.5f, muted = true)
        tvТр.text = com.langbot.app.util.wholeWords(tvТр.text.toString())
        tvТр.textDirection = View.TEXT_DIRECTION_LTR
        tvТр.textAlignment = View.TEXT_ALIGNMENT_VIEW_START

        line.addView(tvНомер)
        line.addView(tvТекст)
        line.addView(tvПеревод)
        line.addView(tvТр)
        line.layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        return line
    }

    private fun addTagTable(parent: LinearLayout, rows: List<com.langbot.app.network.ExtraRow>) {
        val table = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            layoutDirection = View.LAYOUT_DIRECTION_LTR
        }
        val lp = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        lp.topMargin = dpToPx(4)
        table.layoutParams = lp
        rows.forEach { table.addView(tagTableRow(it)) }
        parent.addView(table)
    }

    private fun tagTableRow(row: com.langbot.app.network.ExtraRow): LinearLayout {
        val line = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutDirection = View.LAYOUT_DIRECTION_LTR
        }
        // Подсветка своей строки: фон ячеек, а не рамка — рамка спорила бы с
        // сеткой таблицы.
        // Своя строка жёлтым, непройденные серым: видно и где ты сейчас, и
        // докуда дошёл по набору.
        val bg = when {
            row.self -> Color.parseColor("#fff3cd")
            !row.studied -> Color.parseColor("#f2f2f2")
            else -> Color.TRANSPARENT
        }

        fun cell(text: String, weight: Float, rtl: Boolean, big: Boolean, muted: Boolean,
                 single: Boolean = false): TextView {
            val tv = TextView(this)
            tv.text = text
            // Номер не переносится: «1105» разрывалось на «11» и «05». Если места
            // всё же не хватит, текст обрежется многоточием, а это ловит проверка
            // вёрстки в ScreenshotTest — молча испорченным он не останется.
            if (single) {
                tv.maxLines = 1
                tv.ellipsize = android.text.TextUtils.TruncateAt.END
            }
            tv.textSize = if (big) 20f else 14f
            if (muted) tv.setTextColor(Color.parseColor("#777777"))
            // Текст непройденного тоже бледнее — одной заливки мало, если
            // строка стоит между двумя такими же.
            if (!row.studied && !row.self) tv.setTextColor(Color.parseColor("#9a9a9a"))
            if (row.self) tv.setTypeface(null, android.graphics.Typeface.BOLD)
            tv.textDirection = if (rtl) View.TEXT_DIRECTION_RTL else View.TEXT_DIRECTION_LTR
            tv.textAlignment = if (rtl) View.TEXT_ALIGNMENT_VIEW_END else View.TEXT_ALIGNMENT_VIEW_START
            tv.setPadding(dpToPx(6), dpToPx(4), dpToPx(6), dpToPx(4))
            tv.background = GradientDrawable().apply {
                setStroke(dpToPx(1), Color.parseColor("#d0d0d0"))
                setColor(bg)
            }
            tv.layoutParams = LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.MATCH_PARENT, weight)
            return tv
        }

        // Порядок колонок: номер, перевод, слово, транскрипция. Слово стоит
        // перед транскрипцией — читают его, а транскрипция уточняет.
        line.addView(cell(row.rank?.toString() ?: "", 1.5f,
            rtl = false, big = false, muted = true, single = true))
        line.addView(cell(row.ru, 3f, rtl = false, big = false, muted = false))
        line.addView(cell(row.foreign, 3f, rtl = true, big = true, muted = false))
        line.addView(cell(if (row.ipa.isBlank()) "" else "[${row.ipa}]", 2.5f,
            rtl = false, big = false, muted = true))
        return line
    }

    /**
     * Строка таблицы доп. информации — те же четыре колонки, что у группы тега:
     * номер, перевод, слово, транскрипция.
     *
     * Прежде колонок было две, и слово с транскрипцией шли одной ячейкой: две
     * соседние таблицы на одной карточке выглядели по-разному. У огласовок
     * номера нет — колонка пустая, зато ширины совпадают.
     */
    private fun extraTableRow(foreign: String, ru: String, ipa: String, rank: Int?,
                              headerCell: Boolean, studied: Boolean = true): LinearLayout {
        val line = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            layoutDirection = View.LAYOUT_DIRECTION_LTR
        }

        fun cell(html: String, rtl: Boolean, big: Boolean, weight: Float,
                 muted: Boolean = false, single: Boolean = false): TextView {
            val tv = TextView(this)
            tv.text = android.text.Html.fromHtml(html, android.text.Html.FROM_HTML_MODE_COMPACT)
            // Иврит крупнее: огласовка — мелкие знаки под буквами, и в общем
            // кегле её просто не разглядеть, а ради неё блок и заводился.
            tv.textSize = if (big) 22f else 15f
            if (muted) tv.setTextColor(Color.parseColor("#777777"))
            // Номер не переносится: «1105» рвалось на «11» и «05».
            if (single) {
                tv.maxLines = 1
                tv.ellipsize = android.text.TextUtils.TruncateAt.END
            }
            tv.textDirection = if (rtl) View.TEXT_DIRECTION_RTL else View.TEXT_DIRECTION_LTR
            tv.textAlignment = if (rtl) View.TEXT_ALIGNMENT_VIEW_END else View.TEXT_ALIGNMENT_VIEW_START
            if (headerCell) tv.setTextColor(Color.parseColor("#666666"))
            // До этого слова человек ещё не дошёл: строку гасим, но оставляем —
            // у глагола иначе от парадигмы почти ничего не видно.
            if (!studied) tv.setTextColor(Color.parseColor("#9a9a9a"))
            tv.setPadding(dpToPx(6), dpToPx(4), dpToPx(6), dpToPx(4))
            tv.background = GradientDrawable().apply {
                setStroke(dpToPx(1), Color.parseColor("#d0d0d0"))
                setColor(when {
                    headerCell -> Color.parseColor("#f5f5f5")
                    !studied -> Color.parseColor("#f2f2f2")
                    else -> Color.TRANSPARENT
                })
            }
            tv.layoutParams = LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.MATCH_PARENT, weight)
            return tv
        }

        // Ширины те же, что у таблицы тега: номер, перевод, слово, транскрипция.
        line.addView(cell(rank?.toString() ?: "", rtl = false, big = false, weight = 1.5f,
                          muted = true, single = true))
        line.addView(cell(ru, rtl = false, big = false, weight = 3f))
        line.addView(cell(foreign, rtl = true, big = !headerCell, weight = 3f))
        line.addView(cell(if (ipa.isBlank()) "" else "[$ipa]", rtl = false, big = false,
                          weight = 2.5f, muted = true))
        line.layoutParams = LinearLayout.LayoutParams(
            LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT)
        return line
    }

    private fun dpToPx(dp: Int): Int =
        (dp * resources.displayMetrics.density + 0.5f).toInt()

    private fun releasePlayers() {
        // Плееры цепочки вариантов не лежат в players, поэтому их обрывает именно
        // это: без него звук предыдущей карточки доигрывал поверх следующей.
        stopPlayback()
        for (p in players) {
            try { if (p.isPlaying) p.stop(); p.release() } catch (_: Exception) {}
        }
        players.clear()
    }

    private fun setLoading(on: Boolean) {
        binding.loadingBar.visibility = if (on) View.VISIBLE else View.GONE
        if (!on) binding.swipeRefresh.isRefreshing = false
    }
}
