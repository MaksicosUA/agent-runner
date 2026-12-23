"""Receiving, transcribing, answering and cleaning up, with an invented Telegram."""

import io
import sqlite3
import unittest
from unittest import mock

from tests.fakes import OWNER, START, STRANGER, LostStderr, ServiceCase, wait_until
from voice_inbox import journal, messages
from voice_inbox.service import OUTAGE_PAUSE, RUN_PAUSES, SPEECH_PAUSES
from voice_inbox.speech import SpeechError, SpeechStopped
from voice_inbox.store import WrongState
from voice_inbox.telegram import MAX_FILE_BYTES, TelegramError


class ReceivingTests(ServiceCase):
    def test_a_recording_becomes_a_text_and_the_user_sees_it(self):
        self.telegram.voice()
        self.everything()
        item = self.only()
        self.assertEqual((item.state, item.source, item.text), ("transcribed", "voice", "розпізнаний текст"))
        self.assertEqual(item.id, f"tg-{START + 1}-1")
        self.assertEqual(self.telegram.reactions, [(OWNER, 1, "👀")])
        self.assertEqual(self.telegram.sent, [(OWNER, "Прийняв. Розпізнав так:\n\nрозпізнаний текст", 1)])

    def test_a_typed_idea_skips_the_speech_model(self):
        self.telegram.message(text="  Ідея з клавіатури\nдругий рядок ")
        self.everything()
        item = self.only()
        self.assertEqual((item.state, item.source, item.text), ("transcribed", "text", "  Ідея з клавіатури\nдругий рядок "))
        self.assertEqual(self.recognizer.calls, [])
        self.assertEqual(self.telegram.texts, [messages.ACCEPTED_TEXT])

    def test_strangers_and_groups_get_no_answer(self):
        self.telegram.voice(sender=STRANGER)
        self.telegram.message(text="привіт", sender=STRANGER)
        self.telegram.message(text="/status", sender=STRANGER)
        self.telegram.message(text="у групі", chat=-77, chat_type="group")
        self.telegram.message(text="чужий у чаті власника", sender=STRANGER, chat=OWNER)
        self.telegram.message(text="канал", chat=OWNER, chat_type="channel")
        self.telegram.update(edited_message={"text": "виправлене"})
        self.everything()
        self.assertEqual(self.store.ids(), set())
        self.assertEqual((self.telegram.sent, self.telegram.reactions, self.telegram.downloads), ([], [], []))
        self.assertEqual(self.poll(), 0, "ignored messages must be confirmed too")

    def test_the_log_holds_no_text_and_no_chat_id(self):
        self.telegram.message(text="таємна думка")
        self.telegram.message(text="чужа думка", sender=STRANGER)
        self.telegram.voice()
        self.everything()
        log = "\n".join(self.log)
        for secret in ("думка", "розпізнаний", str(OWNER), str(STRANGER)):
            self.assertNotIn(secret, log)
        self.assertIn("accepted", log)

    def test_other_kinds_are_refused_with_a_word(self):
        self.telegram.message(photo=[{"file_id": "x"}])
        self.telegram.message(document={"file_id": "x"})
        self.telegram.message(text=" \n ")
        self.everything()
        self.assertEqual(self.telegram.texts, [messages.UNSUPPORTED] * 3)
        self.assertEqual(self.store.ids(), set())

    def test_too_long_and_too_large_recordings_are_refused_before_the_download(self):
        self.telegram.voice(duration=601)
        self.telegram.voice(size=MAX_FILE_BYTES + 1)
        self.everything()
        self.assertEqual(self.telegram.texts, [messages.too_long(600), messages.FILE_TOO_LARGE])
        self.assertIn("10 хв", self.telegram.texts[0])
        self.assertEqual((self.store.ids(), self.telegram.downloads), (set(), []))

    def test_the_limits_themselves_are_allowed(self):
        self.telegram.voice(duration=600, size=MAX_FILE_BYTES)
        self.poll()
        self.assertEqual(len(self.store.ids()), 1)

    def test_broken_updates_do_not_block_the_next_message(self):
        self.telegram.update(message="не об'єкт")
        self.telegram.update(message={"chat": {"id": OWNER, "type": "private"}, "from": {"id": OWNER}, "text": "без номера"})
        self.telegram.message(voice={"file_id": 5})
        update = self.telegram.message(text="дата поза межами")
        update["message"]["date"] = 2**70
        self.telegram.message(text="добра ідея")
        self.everything()
        self.assertEqual(self.only().text, "добра ідея")
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.telegram.texts, [messages.UNSUPPORTED, messages.NOT_TAKEN, messages.ACCEPTED_TEXT])

    def test_any_fault_in_one_message_skips_that_message_only(self):
        real = self.service._answer

        def answer(message):
            if message.text == "отруйна":
                raise IndexError("list index out of range")
            return real(message)

        self.service._answer = answer
        self.telegram.message(text="отруйна")
        self.telegram.message(text="отруйна", sender=STRANGER)
        self.telegram.message(text="наступна")
        self.everything()
        self.assertEqual(self.only().text, "наступна")
        self.assertEqual(self.telegram.texts, [messages.NOT_TAKEN, messages.ACCEPTED_TEXT])
        self.assertEqual(self.service.health()["last_error"]["code"], "bad_update")

    def test_a_stranger_gets_no_answer_even_when_the_message_breaks_something(self):
        self.telegram.message(text="чужа", sender=STRANGER)
        with mock.patch("voice_inbox.service.read_press", side_effect=IndexError):
            self.everything()
        self.assertEqual((self.telegram.sent, self.store.ids(), self.poll()), ([], set(), 0))

    def test_a_fault_of_the_machine_skips_nothing(self):
        for fault in (sqlite3.OperationalError("disk is full"), OSError(28, "no space"), MemoryError()):
            with self.subTest(type(fault).__name__):
                self.telegram.message(text=f"ідея {type(fault).__name__}")
                before, real, faults = len(self.store.ids()), self.store.accept, [fault]

                def accept(*args, real=real, faults=faults):
                    if faults:
                        raise faults.pop()  # once: skipping the message would work
                    return real(*args)

                with mock.patch.object(self.store, "accept", accept), self.assertRaises(type(fault)):
                    self.poll()
                self.assertEqual(len(self.store.ids()), before)
                self.poll()
                self.assertEqual(len(self.store.ids()), before + 1)

    def test_a_text_that_starts_with_a_page_of_blanks(self):
        self.telegram.message(text="\u2028" * 600 + "думка")
        self.everything()
        self.telegram.message(text="/review")
        self.telegram.message(text="наступна")
        self.everything()
        self.assertEqual(self.telegram.texts[1], "Чекає на ваше рішення:\n\nдумка")
        self.assertEqual(self.store.undecided_count(), 2)
        self.assertIsNone(self.service.health()["last_error"])

    def test_half_an_emoji_and_nul_do_not_break_the_queue(self):
        self.telegram.message(text="ідея \ud83d\0кінець")
        self.poll()
        self.assertEqual(self.only().text, "ідея ?кінець")

    def test_preview_is_cut_but_the_text_is_kept(self):
        self.recognizer.answers = ["слово " * 200]
        self.telegram.voice()
        self.everything()
        self.assertEqual(len(self.only().text), 1200)
        self.assertTrue(self.telegram.texts[0].endswith("слово…"))
        self.assertLess(len(self.telegram.texts[0]), 540)


class RepeatTests(ServiceCase):
    def test_the_same_message_is_queued_once(self):
        update = self.telegram.message(text="одна ідея")
        self.everything()
        self.telegram.updates = [dict(update, update_id=900)]
        self.everything()
        self.assertEqual(len(self.store.ids()), 1)
        self.assertEqual(self.telegram.texts, [messages.ACCEPTED_TEXT])

    def test_a_message_is_confirmed_only_after_it_is_saved(self):
        self.telegram.message(text="ідея")
        real, self.store._add_replies = self.store._add_replies, lambda _: (_ for _ in ()).throw(sqlite3.OperationalError)
        with self.assertRaises(sqlite3.OperationalError):
            self.poll()
        self.assertEqual((self.store.ids(), self.store.offset()), (set(), None))
        self.store._add_replies = real
        self.poll()
        self.assertEqual(self.telegram.offsets, [None, None])
        self.assertEqual(self.only().text, "ідея")

    def test_after_the_confirmation_no_old_number_is_kept(self):
        self.telegram.message(text="перша")
        self.poll()
        self.assertEqual(self.store.offset(), 501)
        self.poll()
        self.assertIsNone(self.store.offset())
        self.telegram.next_update = 7  # after a quiet week Telegram starts from a random number
        self.telegram.message(text="друга")
        self.poll()
        self.poll()
        self.assertEqual([item.text for item in self.store.undecided()], ["перша", "друга"])
        self.assertEqual(self.telegram.offsets, [None, 501, None, 8])

    def test_restart_between_all_steps(self):
        self.telegram.voice()
        for step in (self.poll, self.speak, self.send):
            step()
            self.restart()
        item = self.only()
        self.assertEqual(item.state, "transcribed")
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(len(self.recognizer.calls), 1)
        self.approve()
        self.restart()
        self.store.sent(item.id, "r-1")
        self.restart()
        self.assertEqual([(i.state, i.run_id) for i in self.pending()], [("sent", "r-1")])
        self.service.done(item.id, "r-1", "succeeded", [{"path": "a/2026-12-23 · Назва.md"}])
        self.restart()
        self.send()
        self.assertEqual(self.telegram.texts[-1], "Записав: Назва")


class SpeechTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.telegram.voice()
        self.poll()

    def test_three_attempts_with_pauses_then_the_user_is_told(self):
        self.recognizer.answers = [SpeechError("speech_failed")]
        for pause in SPEECH_PAUSES:
            self.speak()
            self.assertEqual(self.only().state, "received")
            self.clock.time += pause - 1
            self.assertFalse(self.service.speech_once(), "the pause is not over")
            self.clock.time += 1
        self.speak()
        self.send()
        self.assertEqual((self.only().state, self.only().error), ("failed", "speech_failed"))
        self.assertEqual(len(self.recognizer.calls), 3)
        self.assertEqual(self.telegram.texts, [messages.speech_failed("speech_failed")])
        self.assertTrue(list(self.audio.iterdir()), "the recording stays for another attempt")

    def test_retry_command_starts_again_with_the_saved_recording(self):
        self.recognizer.answers = [SpeechError("speech_failed")]
        for _ in range(3):
            self.speak()
            self.clock.time += 1000
        self.recognizer.answers = ["тепер добре"]
        self.telegram.message(text="/retry")
        self.everything()
        self.assertEqual((self.only().state, self.only().text), ("transcribed", "тепер добре"))
        self.assertEqual(self.telegram.downloads, ["file-1"], "no second download")
        self.assertIn("Пробую ще раз: 1.", self.telegram.texts)

    def test_a_silent_recording_is_closed_at_once(self):
        self.recognizer.answers = [SpeechError("no_speech")]
        self.speak()
        self.send()
        self.assertEqual((self.only().state, len(self.recognizer.calls)), ("done", 1))
        self.assertEqual(self.telegram.texts, [messages.speech_failed("no_speech")])
        self.assertEqual(self.pending(), [])

    def test_no_connection_does_not_use_up_the_attempts(self):
        self.telegram.fail["download"] = [TelegramError("network")] * 10
        for _ in range(10):
            self.speak()
            self.clock.time += OUTAGE_PAUSE
        self.assertEqual((self.only().state, self.only().speech_attempts), ("received", 0))
        self.speak()
        self.assertEqual(self.only().state, "transcribed")

    def test_a_full_disk_does_not_use_up_the_attempts(self):
        self.telegram.fail["download"] = [OSError(28, "No space left")] * 5
        for _ in range(5):
            self.speak()
            self.clock.time += OUTAGE_PAUSE
        self.speak()
        self.assertEqual(self.only().state, "transcribed")

    def test_a_machine_that_cannot_start_the_child_does_not_use_up_the_attempts(self):
        self.recognizer.answers = [*[OSError(12, "Cannot allocate memory")] * 5, "нарешті"]
        for _ in range(5):
            self.speak()
            self.assertEqual((self.only().state, self.only().speech_attempts), ("received", 0))
            self.clock.time += OUTAGE_PAUSE
        self.speak()
        self.assertEqual(self.only().text, "нарешті")

    def test_the_download_is_not_an_attempt(self):
        """A stop may end the process in the middle of a slow download, so nothing may be counted by then."""
        counted, real = [], self.telegram.download

        def download(file_id, target):
            counted.append(self.only().speech_attempts)
            real(file_id, target)
            self.service.stop.set()

        self.telegram.download = download
        self.assertFalse(self.service.speech_once())
        self.assertEqual((counted, self.only().speech_attempts, self.recognizer.calls), ([0], 0, []))
        self.telegram.download = real
        self.restart()
        self.speak()
        self.assertEqual((self.only().state, self.telegram.downloads), ("transcribed", ["file-1"]))

    def test_a_file_telegram_refuses_fails_after_three_attempts(self):
        self.telegram.files.clear()
        for _ in range(3):
            self.speak()
            self.clock.time += 1000
        self.assertEqual((self.only().state, self.only().error), ("failed", "telegram_rejected"))
        self.assertEqual(self.recognizer.calls, [])

    def test_a_larger_file_than_announced_is_closed(self):
        self.telegram.fail["download"] = [TelegramError("file_too_large")]
        self.everything()
        self.assertEqual(self.only().state, "done")
        self.assertEqual(self.telegram.texts, [messages.FILE_TOO_LARGE])

    def test_stopping_the_service_is_not_an_attempt(self):
        self.recognizer.answers = [SpeechStopped()]
        for _ in range(5):
            self.assertFalse(self.service.speech_once())
        self.assertEqual((self.only().state, self.only().speech_attempts), ("received", 0))

    def test_a_recording_that_kills_the_service_is_given_up(self):
        for _ in range(3):  # the service died after the attempt was counted
            self.store.begin_speech(self.only().id)
            self.restart()
        self.speak()
        self.assertEqual((self.only().state, self.only().error), ("failed", "speech_crashed"))
        self.assertEqual(self.recognizer.calls, [])

    def test_a_paused_recording_does_not_hold_up_the_next(self):
        self.telegram.voice("file-2")
        self.poll()
        self.recognizer.answers = [SpeechError("speech_failed"), "друга"]
        self.speak()
        self.assertEqual([item.text for item in self.store.undecided()], ["друга"])


class ReplyTests(ServiceCase):
    def test_replies_wait_for_the_connection_and_keep_their_order(self):
        self.telegram.message(text="раз")
        self.telegram.message(text="/help")
        self.poll()
        self.telegram.fail["send_message"] = [TelegramError("network"), TelegramError("rate_limited", retry_after=9)]
        for _ in range(2):
            with self.assertRaises(TelegramError):
                self.service.send_once()
            self.restart()
        self.send()
        self.assertEqual(self.telegram.texts, [messages.ACCEPTED_TEXT, messages.HELP])

    def test_a_refused_reply_does_not_block_the_next(self):
        self.telegram.voice()
        self.telegram.fail["react"] = [TelegramError("rejected")]
        self.everything()
        self.assertEqual(self.telegram.reactions, [])
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(self.store.replies_waiting(), 0)

    def test_commands(self):
        for text in ("/start", "/help@my_bot", "/STATUS", "/retry", "/нісенітниця", "/nothing"):
            self.telegram.message(text=text)
        self.everything()
        self.assertEqual(self.telegram.texts, [
            messages.HELP, messages.HELP, "Черга порожня.", "Немає чого повторювати.", messages.ACCEPTED_TEXT,
            messages.UNKNOWN_COMMAND])
        self.assertEqual(self.only().text, "/нісенітниця", "not a Telegram command, so it is an idea")

    def test_status_counts(self):
        self.telegram.voice()
        self.telegram.message(text="ідея")
        self.telegram.message(text="/status")
        self.poll()
        self.send()
        self.assertEqual(self.telegram.texts[-1], "Розпізнаю: 1\nЧекають на ваше рішення: 1. /review — показати\n"
                                                  "Чекають на запис в Obsidian: 0")
        self.approve()
        self.telegram.message(text="/status")
        self.poll()
        self.send()
        self.assertEqual(self.telegram.texts[-1], "Розпізнаю: 1\nЧекають на запис в Obsidian: 1")


class DecisionTests(ServiceCase):
    """Nothing reaches the model before the owner says so."""

    def setUp(self):
        super().setUp()
        self.telegram.message(text="добра ідея")
        self.telegram.voice()
        self.everything()
        self.first, self.second = (item.id for item in self.store.undecided())

    def test_both_kinds_ask_and_wait(self):
        self.assertEqual(self.telegram.buttons, [
            (9001, [(messages.APPROVE, f"ok:{self.first}"), (messages.DELETE, f"no:{self.first}")]),
            (9002, [(messages.APPROVE, f"ok:{self.second}"), (messages.DELETE, f"no:{self.second}")])])
        self.clock.time += 30 * 86400
        self.service.cleanup()
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.store.undecided()), 2, "no decision is not a decision")
        with self.assertRaises(WrongState):
            self.store.sent(self.first, "r-1")
        with self.assertRaises(WrongState):
            self.service.done(self.first, "r-1", "succeeded", [{"path": "a.md"}])
        self.assertEqual(self.store.undecided_count(), 2)

    def test_a_double_press_is_no_error(self):
        for _ in range(2):
            self.telegram.press(f"ok:{self.first}", message_id=9001)
        self.telegram.press(f"ok:{self.first}", message_id=9005)  # the same idea under a message of /review
        self.poll()
        self.send()
        self.assertEqual([number for _, number, _ in self.telegram.marks], [9001, 9005])
        self.assertIsNone(self.service.health()["last_error"])
        self.assertEqual(self.store.replies_waiting(), 0)

    def test_numbers_are_counted_without_reading_the_texts(self):
        asked = []
        self.store._db.set_trace_callback(asked.append)
        self.service.health()
        self.service._command("status")
        self.assertTrue(asked)
        self.assertEqual([sql for sql in asked if "COUNT" not in sql], [])

    def test_approve_one_and_delete_the_other(self):
        self.telegram.press(f"ok:{self.first}", message_id=9001)
        self.telegram.press(f"no:{self.second}", message_id=9002)
        self.poll()
        self.send()
        self.assertEqual([item.id for item in self.pending()], [self.first])
        self.assertEqual(self.store.ids(), {self.first})
        self.assertEqual(self.telegram.marks, [(OWNER, 9001, "✅ Віддано на розбір"), (OWNER, 9002, "🗑 Видалено")])
        self.assertEqual([text for _, text in self.telegram.notices],
                         [messages.DECISIONS["approved"][1], messages.DECISIONS["deleted"][1]])
        self.assertEqual(self.poll(), 0, "a press is confirmed like a message")
        self.service.cleanup()
        self.assertEqual(list(self.audio.iterdir()), [], "the recording goes too")

    def test_a_late_press_changes_nothing_and_says_why(self):
        def outcome(action="no"):
            self.telegram.press(f"{action}:{self.first}")
            self.poll()
            return self.telegram.notices[-1][1]

        self.telegram.press(f"ok:{self.first}")
        self.assertEqual(outcome(), messages.DECISIONS["taken"][1], "a run may have it already")
        self.store.sent(self.first, "r-1")
        self.assertEqual(outcome(), messages.DECISIONS["taken"][1])
        self.service.done(self.first, "r-1", "succeeded", [{"path": "a.md"}])
        self.assertEqual(outcome("ok"), messages.DECISIONS["done"][1])
        self.store._set(self.first, state="failed")
        self.assertEqual(outcome(), messages.DECISIONS["failed"][1])
        self.store.drop(self.first)
        self.assertEqual(outcome("ok"), messages.DECISIONS["unknown"][1])
        self.assertEqual(self.store.ids(), {self.second})

    def test_only_the_owner_can_press(self):
        for who in ({"sender": STRANGER}, {"sender": STRANGER, "chat": OWNER}, {"chat": STRANGER}, {"chat": -5, "chat_type": "group"},
                    {"chat_type": "channel"}):
            self.telegram.press(f"no:{self.first}", **who)
        self.telegram.update(callback_query={"id": "q", "from": {"id": OWNER}, "data": f"no:{self.first}"})
        self.telegram.update(callback_query="не об'єкт")
        self.poll()
        self.assertEqual((len(self.store.undecided()), self.telegram.notices, self.pending()), (2, [], []))

    def test_foreign_data_and_the_label_itself_do_nothing(self):
        for data in ("-", "", f"ok:{self.first} ", f"maybe:{self.first}", "ok:tg-1", "no:' OR 1=1"):
            self.telegram.press(data)
        self.poll()
        self.assertEqual([text for _, text in self.telegram.notices], [""] * 6)
        self.assertEqual((len(self.store.undecided()), self.store.replies_waiting()), (2, 0))

    def test_a_decision_survives_a_lost_connection_and_a_restart(self):
        self.telegram.fail["answer_button"] = [TelegramError("network")]
        self.telegram.press(f"ok:{self.first}", message_id=9001)
        self.poll()
        self.telegram.fail["set_buttons"] = [TelegramError("network")]
        with self.assertRaises(TelegramError):
            self.service.send_once()
        self.restart()
        self.send()
        self.assertEqual([item.id for item in self.pending()], [self.first])
        self.assertEqual(self.telegram.marks, [(OWNER, 9001, "✅ Віддано на розбір")])

    def test_a_decision_and_its_confirmation_are_saved_together(self):
        update = self.telegram.press(f"ok:{self.first}")
        with mock.patch.object(self.store, "_move_past", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.poll()
        self.assertEqual((self.pending(), self.store.replies_waiting(), self.telegram.notices), ([], 0, []))
        self.poll()
        self.assertEqual(self.store.offset(), update["update_id"] + 1)
        self.assertEqual([item.id for item in self.pending()], [self.first])

    def test_review_shows_what_waits(self):
        self.telegram.buttons.clear()
        self.telegram.message(text="/status")
        self.telegram.message(text="/review")
        self.poll()
        self.send()
        self.assertIn("рішення: 2", self.telegram.texts[-3])
        self.assertEqual(self.telegram.sent[-2:], [
            (OWNER, "Чекає на ваше рішення:\n\nдобра ідея", 1),
            (OWNER, "Чекає на ваше рішення:\n\nрозпізнаний текст", 2)])
        self.assertEqual([buttons[0][1] for _, buttons in self.telegram.buttons], [f"ok:{self.first}", f"ok:{self.second}"])
        self.approve()
        self.telegram.message(text="/review")
        self.poll()
        self.send()
        self.assertEqual(self.telegram.texts[-1], messages.NOTHING_TO_REVIEW)

    def test_the_log_names_the_decision_and_no_text(self):
        self.approve()
        self.assertIn(f"{self.first}: button, approved", self.log)
        self.assertNotIn("ідея", "\n".join(self.log))


class RunnerTests(ServiceCase):
    def setUp(self):
        super().setUp()
        self.telegram.message(text="ідея")
        self.everything()
        self.approve()
        self.send()
        self.id = self.only().id
        self.telegram.sent.clear()

    def test_written_notes_are_reported_once(self):
        self.store.sent(self.id, "r-1")
        notes = [{"path": "01_ideas/agent-feeds/voice/2026-12-23 · Кнопка.md", "projects": ["Voxentra"]},
                 {"path": "01_ideas/agent-feeds/voice/2026-12-23 · Дата на картці.md"}]
        for _ in range(2):
            self.service.done(self.id, "r-1", "succeeded", notes)
        self.send()
        self.assertEqual(self.telegram.texts, ["Записав:\n• Кнопка · Voxentra\n• Дата на картці"])
        self.assertEqual(self.pending(), [])

    def test_three_failed_runs_with_pauses_then_the_user_is_told(self):
        for number, pause in enumerate(RUN_PAUSES, 1):
            self.store.sent(self.id, f"r-{number}")
            for _ in range(2):  # a repeated report must not count twice
                self.assertEqual(self.service.run_failed(self.id, f"r-{number}", "model_error"), "transcribed")
            self.assertEqual(self.pending(), [])
            self.clock.time += pause
            self.assertEqual([item.id for item in self.pending()], [self.id])
        self.store.sent(self.id, "r-3")
        for _ in range(2):
            self.assertEqual(self.service.run_failed(self.id, "r-3", "model_error"), "failed")
        self.send()
        self.assertEqual(self.telegram.texts, [messages.run_failed("model_error")])
        self.assertEqual(self.only().text, "ідея", "the text stays")
        self.telegram.message(text="/retry")
        self.poll()
        self.assertEqual([item.state for item in self.pending()], ["transcribed"])

    def test_a_sent_text_stays_visible_however_long_the_run_takes(self):
        self.store.sent(self.id, "r-1")
        self.clock.time += 40 * 86400
        self.service.cleanup()
        self.assertEqual([(item.state, item.run_id) for item in self.pending()], [("sent", "r-1")])


class CleanupTests(ServiceCase):
    def test_finished_ideas_go_after_a_week_and_failed_ones_stay(self):
        for name in ("done", "failed", "waiting"):
            self.telegram.voice(name)
        self.poll()
        self.speak()
        self.approve()
        done, failed, waiting = (item.id for item in self.pending())
        self.store.sent(done, "r-1")
        self.service.done(done, "r-1", "succeeded", [{"path": "a.md"}])
        self.store._set(failed, state="failed")
        foreign = self.audio / "notes.txt"
        foreign.write_text("не моє")
        for name in ("tg-1-1.ogg", f"{waiting}.ogg.part"):
            (self.audio / name).write_bytes(b"x")

        self.clock.time += 7 * 86400
        self.service.cleanup()
        self.assertEqual(self.store.ids(), {done, failed, waiting}, "seven full days are kept")
        self.assertEqual({path.name for path in self.audio.iterdir()},
                         {f"{done}.ogg", f"{failed}.ogg", f"{waiting}.ogg", "notes.txt"})
        self.clock.time += 1
        self.service.cleanup()
        self.assertEqual(self.store.ids(), {failed, waiting})
        self.assertEqual({path.name for path in self.audio.iterdir()},
                         {f"{failed}.ogg", f"{waiting}.ogg", "notes.txt"})


class LoopTests(ServiceCase):
    def test_the_loops_carry_a_message_through_and_stop(self):
        self.telegram.voice()
        self.service.start()
        self.addCleanup(self.service.shut_down)
        self.assertTrue(wait_until(lambda: self.telegram.sent))
        self.service.shut_down(timeout=5)
        self.assertTrue(wait_until(lambda: not any(thread.is_alive() for thread in self.service._threads)))

    def test_a_lost_journal_stops_nothing(self):
        self.restart(log=journal.log)
        self.telegram.fail["get_updates"] = [TelegramError("network")]  # the first line is about an error
        with mock.patch("sys.stderr", LostStderr()):
            self.service.start()
            self.addCleanup(self.service.shut_down)
            for number, text in enumerate(("перша", "друга"), 1):
                self.telegram.message(text=text)
                self.assertTrue(wait_until(lambda: len(self.store.ids()) == number), text)
            self.assertEqual(self.service.health()["status"], "ok")
            self.service.shut_down(timeout=5)

    def test_the_journal_never_raises(self):
        closed = io.StringIO()
        closed.close()
        for stream in (LostStderr(), closed):
            with mock.patch("sys.stderr", stream):
                journal.log("рядок")
        with mock.patch("sys.stderr", io.StringIO()) as stream:
            journal.log("рядок")
        self.assertEqual(stream.getvalue(), "voice-inbox: рядок\n")

    def test_health_tells_when_a_worker_is_gone(self):
        self.service.start()
        self.addCleanup(self.service.shut_down)
        self.assertEqual(self.service.health()["status"], "ok")
        self.service.shut_down(timeout=5)
        self.assertTrue(wait_until(lambda: self.service.health()["status"] == "broken"))

    def test_pauses_after_errors(self):
        pause = self.service._pause
        self.assertEqual([pause("poll", TelegramError("network"), n) for n in (1, 2, 50)], [2, 4, 60])
        self.assertEqual(pause("send", TelegramError("rate_limited", retry_after=120), 1), 120)
        self.assertEqual(pause("poll", TelegramError("conflict"), 1), 60)
        pause("speech", ValueError("таємний текст"), 1)
        self.assertEqual(self.service.health()["last_error"]["code"], "internal_error")
        self.assertNotIn("таємний", "\n".join(self.log))


if __name__ == "__main__":
    unittest.main()
