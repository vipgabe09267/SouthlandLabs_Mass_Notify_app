"""Server audio policy through the real inbox, presenter payload and audio queue."""
import itertools
import threading
import time
from unittest.mock import Mock, patch

import sll_mass_notify as client
import sll_speech as speech
from sll_protocol import AUDIO_MODES, desktop_audio
from tests.test_sll_client_reliability import IsolatedClientTest, notification
from tests.test_sll_speech import wav


def directive(mode, text="Exit using the north door."):
    tone, tts = AUDIO_MODES[mode]
    return dict(schema=1, mode=mode, tone=tone, tts=tts, speech_text=text if tts else "")


class AudioPolicyTests(IsolatedClientTest):
    def test_matrix_saved_delivery_and_local_preferences(self):
        matrix = itertools.product(AUDIO_MODES, (False, True), (False, True), (False, True))
        for count, (mode, mute, chime, voice) in enumerate(matrix, 1):
            with self.subTest(mode=mode, muted=mute, chime=chime, voice=voice):
                order = []

                def synth(text, output, cancelled, model):
                    order.append(text)
                    wav(output)
                    return True

                audio = speech.NotificationAudio(tone=lambda _: order.append("tone") or 0,
                    stop=lambda: None, on_error=order.append, enabled=voice, muted=mute,
                    chime_enabled=chime, synthesize=synth, play=lambda _: order.append("speech"),
                    resolve_voice=lambda name: name)
                try:
                    key = f"{mode}-{mute}-{chime}-{voice}"
                    payload = notification(key, kind="announcement", title="Announcement",
                        message="Exit using the north door.\nSent by Dispatch", sender="Dispatch",
                        beep="no" if AUDIO_MODES[mode][0] else "yes", desktop_audio=directive(mode))
                    self.assertTrue(self.worker()._accept_payload(payload, "", key))
                    self.instance.pump_inbox()
                    record_id, alert = self.instance.presenter.submit.call_args.args
                    self.assertEqual(alert.event_id, key)
                    for _ in range(2):
                        audio.submit(record_id, alert, 2)
                    with audio._condition:
                        self.assertTrue(audio._condition.wait_for(lambda: not audio._pending and not audio._active, 3))
                    expected = []
                    if not mute and chime and AUDIO_MODES[mode][0]:
                        expected.append("tone")
                    if not mute and voice and AUDIO_MODES[mode][1]:
                        expected.extend(["Exit using the north door.", "speech"])
                    self.assertEqual(order, expected)
                    self.assertEqual(self.instance.inbox.statistics()["pending_receipts"], count)
                finally:
                    audio.close()
                    audio._thread.join(2)

    def test_invalid_audio_cannot_quarantine_a_visual_or_lose_its_receipt(self):
        valid = directive("tones_tts")
        cases = [None, True, [], "tones", {}, {"nested": [[[[[[[[[[]]]]]]]]]]},
                 dict(valid, schema=True), dict(valid, schema=2), dict(valid, mode=[]),
                 dict(valid, tone=1), dict(valid, tts="true"), dict(valid, mode="tones"),
                 dict(valid, mode="unknown"), dict(valid, speech_text="   "), dict(valid, speech_text=None),
                 dict(valid, speech_text="a" * 300000), dict(valid, speech_text="\ud800"),
                 dict(valid, speech_text="\0"), dict(directive("tones"), speech_text="conflict")]
        worker = self.worker()
        for i, invalid in enumerate(cases):
            key = f"invalid-{i}"
            payload = notification(key, kind="announcement", desktop_audio=invalid, beep="yes")
            self.assertTrue(worker._accept_payload(payload, "", key))
            alert = client.extract_alert(payload, "")
            self.assertEqual(alert.body, payload["message"])
            self.assertFalse(alert.beep)
            self.assertEqual(speech.announcement_text(alert), "")
        self.assertEqual(self.instance.inbox.statistics(), dict(pending=len(cases), pending_receipts=len(cases)))
        self.assertFalse(self.instance.inbox.quarantined())

    def test_drill_has_one_explicit_warning_and_never_reads_display_footer(self):
        for value in ("Test announcement. Keep clear.", "TEST: Keep clear.", "This is a drill. Keep clear.",
                      "Exercise. Keep clear.", "Drill. Keep clear."):
            alert = client.extract_alert(notification(kind="announcement", is_test=True,
                desktop_audio=directive("tts", value)), "")
            self.assertEqual(speech.announcement_text(alert), value)
        payload = notification(kind="announcement", is_test=True, desktop_audio=directive("tts"))
        self.assertEqual(speech.announcement_text(client.extract_alert(payload, "")),
                         "Test announcement. Exit using the north door.")
        payload["is_test"] = False
        self.assertEqual(speech.announcement_text(client.extract_alert(payload, "")), "Exit using the north door.")

    def test_legacy_announcements_weather_and_notes_keep_their_audio_behavior(self):
        for beep in (True, False, "yes", "no"):
            alert = client.extract_alert(notification(kind="announcement", beep=beep), "")
            self.assertIsNone(alert.desktop_audio)
            self.assertEqual(alert.beep, beep in (True, "yes"))
            self.assertEqual(speech.announcement_text(alert), "Evacuate. Use the east stairwell.")
        weather = client.extract_alert(notification(instructions="Shelter now."), "")
        self.assertEqual(speech.announcement_text(weather), "Evacuate. Shelter now.. Use the east stairwell.")
        self.assertFalse(desktop_audio(dict(directive("tones"), speech_text=" "))["tone"])

    def test_server_text_does_not_enable_piper_markup(self):
        alert = client.extract_alert(notification(desktop_audio=directive("tts", "[[hi]]  again")), "")
        self.assertEqual(speech.announcement_text(alert), "hi again")

    def test_chime_does_not_wait_for_the_enrollment_update_lock(self):
        # An enrollment update may cancel audio while holding config_lock.
        # A tone callback already owns the audio queue lock.
        played = threading.Event()
        with patch.object(client, "play_alert_sound", side_effect=lambda _: played.set() or 0):
            thread = threading.Thread(target=self.instance.play_notification_sound, args=({},))
            try:
                with self.instance.config_lock:
                    thread.start()
                    self.assertTrue(played.wait(.75))
            finally:
                thread.join(2)

    def test_notification_audio_pauses_for_caller_and_discards_expired_jobs(self):
        played = []
        audio = speech.NotificationAudio(tone=lambda alert: played.append(alert["id"]) or 0,
            stop=Mock(), on_error=played.append, enabled=False, synthesize=Mock(), play=Mock(),
            resolve_voice=lambda name: name)
        try:
            self.assertTrue(audio.begin_page(threading.Event()))
            audio.submit("expired", {"id": "expired"}, 0, time.time() - 1)
            audio.submit("new", {"id": "new"}, 1, time.time() + 10)
            self.assertFalse(played)
            audio.end_page()
            with audio._condition:
                self.assertTrue(audio._condition.wait_for(lambda: not audio._pending and not audio._active, 3))
            self.assertEqual(played, ["new"])
        finally:
            audio.close()
            audio._thread.join(2)
