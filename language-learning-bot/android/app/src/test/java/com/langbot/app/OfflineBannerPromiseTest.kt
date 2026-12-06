package com.langbot.app

import android.content.Intent
import android.widget.TextView
import androidx.test.core.app.ApplicationProvider
import com.langbot.app.offline.OfflineCache
import com.langbot.app.prefs.UserPrefs
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner

/**
 * «Можно продолжать» обещается только тогда, когда есть что нажимать.
 *
 * Владелец (06.12.2026): «при самом первом открытии сессии экран слова ещё
 * совсем пустой, но сообщение подписано — можно нажимать; добавить проверку
 * для такого сообщения — что действительно есть что нажимать».
 */
@RunWith(RobolectricTestRunner::class)
class OfflineBannerPromiseTest {

    @Before
    fun setUp() {
        val ctx = ApplicationProvider.getApplicationContext<android.content.Context>()
        OfflineCache.init(ctx)
        UserPrefs.saveUserId(ctx, "user-1")
    }

    private fun ctxFiles() {
        val ctx = ApplicationProvider.getApplicationContext<android.content.Context>()
        java.io.File(ctx.filesDir, "outbox.json").delete()
    }

    @Test
    fun the_text_promises_to_continue_only_with_buttons_on_screen() {
        assertTrue(StudyActivity.offlineBannerText(2, false, canAnswer = true)
            .contains("можно продолжать"))
        assertFalse(StudyActivity.offlineBannerText(2, false, canAnswer = false)
            .contains("можно"))
        assertTrue(StudyActivity.offlineBannerText(2, false, canAnswer = false)
            .contains("Синхронизация в фоне"))
    }

    @Test
    fun an_empty_study_screen_does_not_say_you_can_continue() {
        val intent = Intent(ApplicationProvider.getApplicationContext(), StudyActivity::class.java)
            .putExtra("language_id", "lang-1").putExtra("language_name", "中文")
        val a = Robolectric.buildActivity(StudyActivity::class.java, intent).create().get()
        // Карточки ещё нет — как при первом открытии, пока сессия грузится,
        // а на телефоне лежат неотправленные ответы.
        a.findViewById<android.view.View>(R.id.staleNotice).visibility = android.view.View.GONE
        ctxFiles()
        OfflineCache.addResult("user-1", "lang-1", "w1", "know")
        a.showOfflineBanner()
        val text = a.findViewById<TextView>(R.id.tvStaleSession).text.toString()
        assertTrue("плашка синхронизации не показалась: «$text»", text.contains("Синхронизация"))
        assertFalse("на пустом экране плашка обещает «можно продолжать»: «$text»",
            text.contains("можно продолжать"))
    }
}
