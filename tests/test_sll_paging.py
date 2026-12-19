"""No live accounts, network sockets, physical speakers or microphones."""
import base64
from datetime import datetime, timezone
import io
import json
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error

import sll_mass_notify as client
import sll_paging as paging
import sll_playback as playback
from sll_paging_probe import FakeStreamingOutput
from tests.test_sll_client_reliability import IsolatedClientTest, authenticated, notification, sse
from tests.test_sll_playback import NativeApi

KEY = "0123456789abcdef" * 2
SECOND = "b" * 32


def page(key=KEY, *, ended=False, start=-1, expires=30):
    def stamp(delta):
        return datetime.fromtimestamp(time.time() + delta, timezone.utc).isoformat()
    return dict(page_id=key, title="Office", message="Incoming live page", started_at=stamp(start),
                expires_at=stamp(expires), ended=ended)


def snapshot(*pages):
    return dict(protocol=1, chunk_path=paging.PAGE_PATH, encoding="pcm_s16le", sample_rate_hz=16000,
                channels=1, poll_interval_ms=1000, window_seconds=8, pages=list(pages))


def chunk(offset, data=b"", *, ended=False, gap=False, key=KEY):
    return dict(ok=True, page_id=key, offset=offset, next_offset=offset + len(data),
                discontinuity=gap, ended=ended, pcm_base64=base64.b64encode(data).decode("ascii"))


def wait_for(condition, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(.005)
    raise AssertionError("Timed out waiting for the audio fixture")


class ProtocolTests(unittest.TestCase):
    def test_strict_format_fixed_route_and_expiry(self):
        now = time.time()
        parse = lambda item: paging.parse_snapshot(item, server_time=now, now=100)
        item = snapshot(page())
        result = parse(item)[KEY]
        self.assertAlmostEqual(result.deadline, 130, delta=1)
        self.assertEqual(parse(snapshot(page(start=-4, expires=-2))), {})
        for key, bad in (("protocol", True), ("channels", 1.0), ("encoding", "wav"),
                         ("chunk_path", "https://outside.example.test/page"), ("chunk_path", "/other"),
                         ("sample_rate_hz", 8000), ("window_seconds", 9), ("poll_interval_ms", 0),
                         ("pages", None), ("pages", [page()] * 65)):
            with self.assertRaises(ValueError):
                parse(dict(item, **{key: bad}))
        for entry in (page("bad"), page("a" * 33), page(ended=1), page(start=4, expires=1),
                      dict(page(), expires_at="today"), dict(page(), message="\ud800")):
            with self.assertRaises(ValueError):
                parse(snapshot(entry))
        with self.assertRaises(ValueError):
            parse(snapshot(page(), page()))

    def test_chunk_boundaries_and_offsets(self):
        largest = b"\x01\x80" * 128000
        self.assertEqual(paging.parse_chunk(chunk(0, largest), KEY, 0)[0], largest)
        self.assertEqual(paging.parse_chunk(chunk(4, gap=True), KEY, 0), (b"", 4, True, False))
        original = chunk(0, b"\0\0")
        for value in (None, [], dict(original, ok=1), dict(original, page_id=SECOND),
                      dict(original, offset=True), dict(original, ended=0),
                      dict(original, discontinuity=1), dict(original, pcm_base64="%%%%"),
                      dict(original, pcm_base64="AAAA"), dict(original, next_offset=4),
                      chunk(2), chunk(1), chunk(-2), chunk(2**64), chunk(0, b"\0"),
                      chunk(0, largest + b"\0\0")):
            with self.assertRaises(ValueError):
                paging.parse_chunk(value, KEY, 0)
        with self.assertRaises(ValueError):
            paging.parse_chunk(chunk(0, gap=True), KEY, 4)

    def test_continuous_native_handle_recycles_headers_and_resets(self):
        api = NativeApi()
        device = playback.StreamingPlayback(api=api)
        device.open()
        device.write(b"\x01\0" * 100)
        device.write(b"\x02\0" * 100)
        self.assertEqual(device.queued(), 400)
        self.assertEqual(api.calls.count("open"), 1)
        self.assertEqual((api.format.channels, api.format.sample_rate, api.format.byte_rate), (1, 16000, 32000))
        device.buffers[0][0].flags |= playback.WHDR_DONE
        self.assertEqual(device.queued(), 200)
        device.reset()
        self.assertFalse(device.queued())
        device.write(b"\0\0")
        with self.assertRaises(playback.PlaybackError):
            device.write(b"\0" * 16000)
        device.close(reset=True)
        self.assertEqual(api.calls.count("prepare"), api.calls.count("unprepare"))
        self.assertEqual(api.calls.count("close"), 1)


class PagingTests(IsolatedClientTest):
    def setUp(self):
        super().setUp()
        app = self.instance
        app.paging_available = True
        app.paging_denials = set()
        app.config["endpoints"][0]["live_paging_enabled"] = True
        self.devices = []
        self.hold = False

        def output():
            device = FakeStreamingOutput(hold=self.hold)
            self.devices.append(device)
            return device
        self.manager = app.paging = paging.LivePaging(app.notification_audio, output=output, interval=.05,
                                                     opening_chime=app.live_page_chime)
        self.w = self.worker()
        self.w.page_chunk = mock.Mock(return_value=chunk(0, b"\x11\x00", ended=True))
        self.addCleanup(self.close)

    def close(self):
        self.manager.close()
        if self.manager.thread:
            self.manager.thread.join(2)
            self.assertFalse(self.manager.thread.is_alive())

    def emit(self, *pages, owner=None, continuous=True):
        self.manager.snapshot(owner or self.w, snapshot(*pages), continuous=continuous, server_time=time.time())

    def done(self):
        wait_for(lambda: not self.manager.active)

    def test_upgrade_off_no_runtime_capability_from_saved_flags(self):
        for value in (None, "yes", 1, [], False):
            profile = client.normalize_endpoint(dict(self.profile, live_paging_enabled=value), 0)
            self.assertFalse(profile["live_paging_enabled"])
        self.assertFalse(client.normalize_config({"endpoint": self.profile["endpoint"]})["endpoints"][0]["live_paging_enabled"])
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.instance.config["endpoints"][0]))
        self.assertEqual(client.endpoint_auth_headers(self.w.endpoint_cfg)["X-SLS-Live-Paging"], "1")
        for key in ("audio_muted", "enabled"):
            self.instance.config[key] = key == "audio_muted"
            self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.w.endpoint_cfg))
            self.instance.config[key] = key == "enabled"
        self.instance.paging_available = False
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.w.endpoint_cfg))

    def test_offsets_partial_empty_final_and_repeated_snapshots(self):
        self.w.page_chunk.side_effect = [chunk(0), chunk(0, b"\1\0"), chunk(2, b"\2\0\3\0", ended=True)]
        self.emit(page())
        for _ in range(20):
            self.emit(page())
        self.done()
        self.assertEqual([c.args[1] for c in self.w.page_chunk.call_args_list], [0, 0, 2])
        self.assertEqual(self.devices[0].played, b"\1\0\2\0\3\0")
        self.assertEqual(self.devices[0].opens, 1)
        self.emit(page(ended=True))
        self.assertIsNone(self.manager.active)
        self.assertFalse(self.instance.inbox.history())
        self.assertFalse(self.instance.inbox.pending_receipts(self.namespace))
        self.assertEqual(self.instance.inbox.cursor(self.namespace), "")

    def test_chime_setting_roundtrips_separately_from_listener_permission(self):
        cfg = client.default_config()
        cfg["endpoints"][1]["live_paging_chime"] = True
        client.save_config(cfg)
        profiles = client.load_config()["endpoints"]
        self.assertEqual([p["live_paging_chime"] for p in profiles], [False, True, False])
        self.assertFalse(any(p["live_paging_enabled"] for p in profiles))
        cfg["endpoints"][0]["live_paging_chime"] = "false"
        client.save_config(cfg)
        with self.assertRaisesRegex(ValueError, "live_paging_chime"):
            client.load_config()

    def test_announcement_chime_opt_in_and_global_sound_controls(self):
        app = self.instance
        profile = app.config["endpoints"][0]
        for value in (1, None, "true", {}, False):
            self.assertFalse(client.normalize_endpoint({"live_paging_chime": value}, 0)["live_paging_chime"])
        self.assertEqual(app.live_page_chime(0), b"")
        profile["live_paging_chime"] = True
        self.assertEqual(client.endpoint_worker_signature(profile), self.w.signature)
        app.config["audio_sound"] = "Purge.wav"
        app.config["announcement_tts_enabled"] = False
        expected = client.paging_chime_pcm(client.resource_path("audio") / "Announcement.wav")
        self.assertEqual(app.live_page_chime(0), expected)
        self.assertEqual(len(expected), 103704)
        self.assertTrue(any(expected))
        self.assertFalse(app.live_page_chime(1))
        app.config["chime_enabled"] = False
        self.assertFalse(app.live_page_chime(0))
        self.emit(page())
        self.done()
        self.assertEqual(self.devices[0].played, b"\x11\0")
        app.config.update(chime_enabled=True, audio_muted=True)
        self.assertFalse(app.live_page_chime(0))
        app.config["audio_muted"] = False
        profile["live_paging_enabled"] = False
        self.assertFalse(app.live_page_chime(0))

    def test_chime_and_first_words_share_one_stream_and_one_offset_sequence(self):
        self.instance.config["endpoints"][0]["live_paging_chime"] = True
        tone = self.instance.live_page_chime(0)
        self.w.page_chunk.side_effect = [chunk(0), chunk(0, b"\x00\x01"), chunk(2, b"\x02\0", ended=True)]
        with mock.patch.object(client, "play_alert_sound") as separate:
            self.emit(page())
            for _ in range(15):
                self.emit(page())
            self.done()
            separate.assert_not_called()
        self.assertEqual(self.devices[0].played, tone + b"\x00\x01\x02\0")
        self.assertEqual([c.args[1] for c in self.w.page_chunk.call_args_list], [0, 0, 2])
        self.assertEqual(self.devices[0].opens, 1)
        self.assertLessEqual(self.devices[0].peak, self.devices[0].MAX_QUEUED)
        self.emit(page(ended=True))
        self.assertEqual(len(self.devices), 1)
        self.assertEqual(self.instance.inbox.statistics(), {"pending_receipts": 0})

    def test_chime_uses_only_leading_whole_silent_frames_across_chunks(self):
        tone = b"\x77\0" * 8
        self.manager.opening_chime = mock.Mock(return_value=tone)
        speech = b"\x00\x01\0\0\0\0\x11\0"
        self.w.page_chunk.side_effect = [chunk(0, b"\0" * 6), chunk(6, b"\0\0" + speech, ended=True)]
        self.emit(page(ended=True))
        self.done()
        self.manager.opening_chime.assert_called_once_with(0)
        self.assertEqual(self.devices[0].played, tone + speech)
        self.assertEqual(self.manager.progress[(self.w.paging_namespace, KEY)].offset, 8 + len(speech))
        self.w.page_chunk.side_effect = [chunk(0, b"\0" * 24 + speech, ended=True, key=SECOND)]
        self.emit(page(SECOND))
        self.done()
        self.assertEqual(self.devices[1].played, tone + b"\0" * 8 + speech)

    def test_no_chime_for_unavailable_empty_late_or_expiring_pages(self):
        self.manager.opening_chime = mock.Mock(return_value=b"\x77\0" * 32000)
        for i, case in enumerate(("empty", "invalid", "late", "expiry", "gap", "backlog")):
            with self.subTest(case=case):
                key = f"{i:032x}"
                audio = b"" if case == "empty" else b"\x10\0" * (128000 if case == "backlog" else 2)
                reply = chunk(16000 if case == "gap" else 0, audio, key=key, gap=case == "gap", ended=True)
                if case == "invalid":
                    reply["pcm_base64"] = "?"
                self.w.page_chunk.return_value = reply
                self.emit(page(key, start=-7 if case == "late" else -1, expires=1 if case == "expiry" else 30))
                self.done()
                self.assertEqual(self.devices[-1].played, b"" if case == "invalid" else audio)

    def test_missing_chime_never_breaks_caller_playback(self):
        self.instance.config["endpoints"][0]["live_paging_chime"] = True
        with mock.patch.object(client, "paging_chime_pcm", side_effect=OSError()):
            self.emit(page())
            self.done()
        self.assertEqual(self.devices[0].played, b"\x11\0")
        self.assertIn("paging-chime", self.instance.faults)
        self.assertTrue(self.instance.live_page_chime(0))
        self.assertNotIn("paging-chime", self.instance.faults)

    def test_cancel_during_chime_discards_the_opening_and_caller(self):
        self.hold = True
        self.instance.config["endpoints"][0]["live_paging_chime"] = True
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        active = self.manager.active
        self.assertTrue(active.chime and active.buffer)
        self.manager.stop(active)
        self.done()
        self.assertFalse(active.chime or active.buffer or self.devices[0].played)
        self.assertTrue(self.devices[0].resets)
        self.emit(page())
        self.assertIsNone(self.manager.active)

    def test_short_ended_first_seen_during_connection_vs_after_disconnect(self):
        self.w._paging_snapshot(snapshot())
        self.w._paging_snapshot(snapshot(page(ended=True)))
        self.done()
        self.assertEqual(self.devices[0].played, b"\x11\x00")
        self.w._drop_paging()
        self.w._paging_snapshot(snapshot(page(SECOND, ended=True)))
        self.w._paging_snapshot(snapshot(page(SECOND, ended=True)))
        self.assertIsNone(self.manager.active)
        self.w.page_chunk.assert_called_once()

    def test_final_bytes_drain_even_if_snapshots_repeat_or_disappear(self):
        self.hold = True
        self.emit(page(ended=True))
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        self.emit(page(ended=True))
        self.emit()
        self.assertFalse(self.manager.active.cancelled.is_set())
        self.assertLessEqual(self.manager.active.deadline - time.monotonic(), 12)
        self.devices[0].hold = False
        self.done()
        self.assertEqual(self.devices[0].played, b"\x11\x00")
        self.assertEqual(self.devices[0].resets, 0)

    def test_replacement_snapshot_starts_next_caller_without_waiting_for_another_event(self):
        self.hold = True
        def caller(session, offset):
            if session.page.page_id == KEY:
                return chunk(offset, b"\1\0" if not offset else b"")
            return chunk(0, b"\2\0", ended=True, key=SECOND)
        self.w.page_chunk.side_effect = caller
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        self.hold = False
        self.emit(page(SECOND))
        wait_for(lambda: len(self.devices) == 2)
        self.done()
        self.assertTrue(self.devices[0].resets)
        self.assertEqual(self.devices[1].played, b"\2\0")

    def test_discontinuity_discards_pending_driver_and_application_bytes(self):
        self.hold = True
        self.instance.config["endpoints"][0]["live_paging_chime"] = True
        def get(session, offset):
            if offset == 0:
                return chunk(0, b"\x03\x00" * 15000)
            self.assertTrue(self.devices[0].written.wait(2))
            return chunk(80000, b"\x04\x00", gap=True, ended=True)
        self.w.page_chunk.side_effect = get
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].resets)
        self.devices[0].hold = False
        self.done()
        self.assertEqual(self.devices[0].played, b"\x04\x00")
        self.assertLessEqual(self.devices[0].peak, 16000)

    def test_backpressure_and_stop_during_download(self):
        self.hold = True
        self.w.page_chunk.return_value = chunk(0, b"\0" * paging.WINDOW_BYTES)
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        self.assertEqual(self.w.page_chunk.call_count, 1)
        session = self.manager.active
        self.assertLessEqual(len(session.buffer), paging.WINDOW_BYTES)
        self.manager.stop(session)
        self.done()
        self.assertFalse(session.buffer)
        self.assertTrue(self.devices[0].resets)
        self.w._drop_paging()
        self.emit(page(), continuous=False)
        self.assertIsNone(self.manager.active)
        self.assertEqual(self.w.page_chunk.call_count, 1)

    def test_stop_aborts_outstanding_request_and_ignores_late_data(self):
        started, abort = threading.Event(), threading.Event()
        def get(session, offset):
            session.attach(abort.set)
            started.set()
            abort.wait(3)
            return chunk(0, b"\1\0", ended=True)
        self.w.page_chunk.side_effect = get
        self.emit(page())
        self.assertTrue(started.wait(2))
        self.manager.stop(self.manager.active)
        self.assertTrue(abort.wait(.25))
        self.done()
        self.assertFalse(self.devices[0].played)
        self.emit(page())
        self.assertIsNone(self.manager.active)

    def test_two_profiles_one_caller_and_separate_stop_markers(self):
        self.hold = True
        app = self.instance
        app.config["endpoints"][1] = dict(app.config["endpoints"][0], username="desktop-2", desktop_client_id="enroll-2")
        other = client.EndpointTransportWorker(app, 1, app.config["endpoints"][1])
        app.workers[1] = other
        other.page_chunk = mock.Mock(return_value=chunk(0, b"\2\0", ended=True))
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        self.emit(page(), owner=other)
        other.page_chunk.assert_not_called()
        self.hold = False
        self.manager.stop(self.manager.active)
        wait_for(lambda: len(self.devices) == 2)
        self.done()
        self.assertTrue(self.devices[0].closed.is_set())
        self.assertEqual(self.devices[1].played, b"\2\0")
        self.assertEqual(self.instance.notification_audio.begin_page.call_count, 2)
        self.assertEqual(self.instance.notification_audio.end_page.call_count, 2)

    def test_failure_backoff_keeps_offset_and_retries_once(self):
        times = []
        def reply(*_):
            times.append(time.monotonic())
            if len(times) == 1:
                raise paging.PageBackoff(.15)
            return chunk(0, b"\1\0", ended=True)
        self.w.page_chunk.side_effect = reply
        self.emit(page())
        self.done()
        self.assertGreaterEqual(times[1] - times[0], .14)
        self.assertEqual([c.args[1] for c in self.w.page_chunk.call_args_list], [0, 0])

    def test_unavailable_and_malformed_chunks_drop_buffers_and_allow_alert(self):
        for key, failure in [(KEY, paging.PageUnavailable()), (SECOND, chunk(0, b"\1"))]:
            self.w.page_chunk.side_effect = [chunk(0, b"\0\0", key=key), failure]
            self.emit(page(key))
            self.done()
            self.assertFalse(self.devices[-1].played)
        self.assertTrue(self.w._accept_payload(notification(), "", "event-1"))
        self.assertEqual(self.instance.inbox.statistics()["pending_receipts"], 1)

    def test_expiry_while_idle_releases_device(self):
        self.w.page_chunk.return_value = chunk(0)
        self.emit(page(expires=.18))
        wait_for(lambda: self.devices and self.devices[0].closed.is_set())
        self.assertIsNone(self.manager.active)
        self.assertGreaterEqual(self.w.page_chunk.call_count, 1)

    def test_denied_listener_preserves_ordinary_delivery_and_drops_capability(self):
        self.w.page_chunk.side_effect = paging.PageDenied()
        self.emit(page())
        self.done()
        self.assertIn(self.namespace, self.instance.paging_denials)
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.w.endpoint_cfg))
        self.assertTrue(self.w._accept_payload(notification(), "", "event-1"))
        self.assertNotIn("incoming", self.instance.listener_status(0, self.instance.config).lower())

    def test_disconnect_rejoins_without_replaying_or_rewinding(self):
        self.manager.opening_chime = mock.Mock(return_value=b"\xaa\0")
        self.w.page_chunk.return_value = chunk(0, b"\1\0")
        self.emit(page())
        wait_for(lambda: self.manager.active.progress.offset == 2)
        self.w._drop_paging()
        self.done()
        self.w.page_chunk.return_value = chunk(16000, b"\2\0", gap=True, ended=True)
        self.emit(page(), continuous=False)
        self.done()
        self.assertEqual(self.w.page_chunk.call_args.args[1], 2)
        self.assertEqual(self.devices[-1].played, b"\2\0")
        self.manager.opening_chime.assert_called_once_with(0)

    def test_device_loss_stops_advertising_capability(self):
        self.manager.output = mock.Mock(side_effect=playback.PlaybackError("No output"))
        self.emit(page())
        self.done()
        self.assertGreater(self.manager.output_retry, time.monotonic())
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.w.endpoint_cfg))
        self.assertTrue(self.w._accept_payload(notification(), "", "event-1"))

    def test_sse_without_id_does_not_reuse_cursor_or_ack(self):
        wire = authenticated("baseline") + sse("live_paging", snapshot())
        wire += sse("live_paging", snapshot(page(ended=True))) + sse("reconnect", {})
        events = list(client.iter_sse_events(io.BytesIO(wire)))
        self.assertEqual([event.event_id for event in events if event.name == "live_paging"], ["", ""])
        self.assertEqual(self.w._consume_stream(io.BytesIO(wire)), (True, True))
        self.done()
        self.assertEqual(self.instance.inbox.cursor(self.namespace), "baseline")
        self.assertEqual(self.instance.inbox.statistics(), {"pending_receipts": 0})
        self.assertEqual(self.devices[0].played, b"\x11\x00")

    def test_invalid_sse_page_does_not_interrupt_regular_notifications(self):
        wire = authenticated("baseline") + b"event: live_paging\ndata: {bad}\n\n"
        wire += sse("notification", notification("normal"), "normal")
        self.assertEqual(self.w._consume_stream(io.BytesIO(wire)), (True, False))
        self.assertEqual(self.instance.inbox.cursor(self.namespace), "normal")
        self.assertEqual(self.instance.inbox.statistics()["pending_receipts"], 1)

    def test_unchanged_poll_snapshot_delivers_short_page_without_backlog(self):
        first = dict(ok=True, events=[notification()], last_event_id="base", live_paging=snapshot())
        second = dict(ok=True, events=[], last_event_id="base", unchanged=True, live_paging=snapshot(page(ended=True)))
        with mock.patch.object(client, "fetch_endpoint", side_effect=[(first, "", time.time()), (second, "", time.time())]), \
             mock.patch.object(self.w.stop_event, "wait", side_effect=[False, True]):
            self.w._run_live_polling()
        self.done()
        self.assertEqual(self.devices[0].played, b"\x11\x00")
        self.assertFalse(self.instance.inbox.history())
        self.assertFalse(self.instance.inbox.pending_receipts(self.namespace))

    def test_live_page_does_not_block_notification_receipt(self):
        self.hold = True
        self.w.authenticated_event.set()
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        self.assertTrue(self.w._accept_payload(notification("normal"), "", "normal"))
        with mock.patch.object(client, "send_receipt_ack") as ack, \
             mock.patch.object(self.w.stop_event, "wait", return_value=True):
            self.w._run_receipts()
        self.assertEqual(ack.call_args.args[1], "normal")
        self.assertTrue(self.manager.active.playing)
        self.assertEqual(self.instance.inbox.statistics()["pending_receipts"], 0)
        self.assertEqual(len(self.instance.inbox.history()), 1)

    def test_stop_paths_interrupt_buffered_audio(self):
        self.hold = True
        for i, action in enumerate(("revoke", "disable", "mute", "sleep", "profile", "shutdown")):
            with self.subTest(action=action):
                app = self.instance
                app.config["audio_muted"] = False
                app.config["endpoints"][0].update(live_paging_enabled=True, live_paging_chime=True,
                                                  username="desktop-1")
                app.paging_available = True
                app.system_signals = client.RecoverySignals()
                self.w = self.worker()
                key = f"{i:032x}"
                self.w.page_chunk = mock.Mock(return_value=chunk(0, b"\1\0", key=key, ended=True))
                self.emit(page(key))
                wait_for(lambda: len(self.devices) == i + 1 and self.devices[i].written.is_set())
                if action == "revoke":
                    self.w._invalidate_auth(revoked=True)
                elif action == "disable":
                    app.disable_listener(0)
                elif action == "mute":
                    app.set_audio_muted(True)
                elif action == "sleep":
                    app.system_signals.signal("suspend")
                elif action == "profile":
                    app.config["endpoints"][0]["username"] = "another"
                else:
                    app.paging.close()
                self.assertTrue(self.devices[i].closed.wait(.5))
                self.done()
                self.assertFalse(self.devices[i].played)
                self.assertTrue(self.devices[i].resets)

    def test_presence_refresh_does_not_advance_an_ordinary_notification_cursor(self):
        self.w.authenticated_event.set()
        self.w.presence_due = 0
        data = dict(ok=True, last_event_id="unobserved", events=[notification("historical")],
                    client={"client_id": "desktop-1"})
        with mock.patch.object(client, "fetch_endpoint", return_value=(data, "")) as fetch, \
             mock.patch.object(self.w.stop_event, "wait", side_effect=(False, True)):
            self.w._refresh_presence()
        self.assertEqual(fetch.call_args.args[1]["X-SLS-Live-Paging"], "1")
        self.assertLessEqual(self.w.presence_due - time.monotonic(), 30)
        self.assertFalse(self.instance.inbox.history())
        self.assertEqual(self.instance.inbox.cursor(self.namespace), "")
        self.assertEqual(self.instance.inbox.statistics()["pending_receipts"], 0)

    def test_enrollment_change_cancels_prior_audio_without_inheriting_stop_state(self):
        self.hold = True
        self.emit(page())
        wait_for(lambda: self.devices and self.devices[0].written.is_set())
        self.assertTrue(self.w._bind_desktop_identity("new-enrollment"))
        self.assertTrue(self.devices[0].closed.wait(.5))
        self.done()
        self.instance.notification_audio.cancel_namespace.assert_called_once_with(self.namespace)
        self.assertNotEqual(self.w.paging_namespace, self.namespace)
        self.hold = False
        self.emit(page())
        self.done()
        self.assertEqual(len(self.devices), 2)
        self.assertTrue(self.devices[-1].played)

    def test_header_is_absent_for_waiting_or_revoked_workers(self):
        self.w._invalidate_auth(revoked=True)
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.w.endpoint_cfg))
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(self.profile))

    def test_page_request_headers_limits_and_http_handling(self):
        profile = self.w.endpoint_cfg
        session = SimpleNamespace(page=SimpleNamespace(page_id=KEY), current=lambda: True, attach=mock.Mock())
        url = f"https://pbx.example.test{paging.PAGE_PATH}?page_id={KEY}&offset=0"
        with mock.patch.object(client.urllib.request, "build_opener") as factory:
            op = factory.return_value.open
            response = op.return_value.__enter__.return_value
            response.status = 200
            response.geturl.return_value = url
            response.read.return_value = json.dumps(chunk(0)).encode()
            self.assertEqual(client.fetch_page_chunk(profile, session, 0), chunk(0))
            req = op.call_args.args[0]
            self.assertEqual(req.full_url, url)
            self.assertEqual(req.get_method(), "GET")
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertEqual(headers["x-sls-client-version"], "1.0.17-beta")
            self.assertEqual(headers["x-sls-payload-schema"], "1")
            self.assertEqual(headers["x-sls-sse-protocol"], "2")
            self.assertEqual(headers["x-sls-live-paging"], "1")
            self.assertTrue(headers["authorization"].startswith("Basic "))
            response.read.assert_called_once_with(524289)
            response.read.return_value = b" " * 524289
            with self.assertRaises(paging.PageUnavailable):
                client.fetch_page_chunk(profile, session, 0)
            for code, error in [(400, paging.PageUnavailable), (401, paging.PageDenied), (403, paging.PageDenied),
                                (404, paging.PageUnavailable), (429, paging.PageBackoff), (503, paging.PageBackoff)]:
                op.side_effect = urllib.error.HTTPError(url, code, "fixture", {"Retry-After": "7"}, io.BytesIO())
                with self.assertRaises(error) as caught:
                    client.fetch_page_chunk(profile, session, 0)
                if code in (429, 503):
                    self.assertEqual(caught.exception.seconds, 7)
            for target in ("https://pbx.example.test/other", "https://other.example.test/page"):
                with self.assertRaises(urllib.error.HTTPError) as blocked:
                    client.SameOriginRedirectHandler().redirect_request(req, io.BytesIO(), 302, "", {}, target)
                blocked.exception.close()

    def test_all_authenticated_routes_use_same_listener_and_identity(self):
        profile = self.instance._listening_profile(self.instance.config["endpoints"][0])
        self.assertIs(profile["_live_listener"], self.w)
        isolated = dict(profile, desktop_client_id="different")
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(isolated))
        with mock.patch.object(client, "open_http_request") as call:
            call.return_value.__enter__.return_value.read.return_value = b'{"ok":true,"event_id":"id"}'
            client.send_receipt_ack(profile, "id")
            headers = dict(call.call_args.args[0].header_items())
            self.assertEqual(headers["X-sls-live-paging"], "1")
        self.instance.disable_listener(0)
        self.assertTrue(self.w.stop_event.is_set())
        self.assertNotIn("X-SLS-Live-Paging", client.endpoint_auth_headers(profile))
        self.assertNotIn("_live_listener", client.CONFIG_PATH.read_text(encoding="utf-8"))
