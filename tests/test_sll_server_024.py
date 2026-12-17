"""SLL server 0.2.4 desktop regression cases. No network or user data."""
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import sll_mass_notify as client
from sll_incidents import IncidentClient, participant_updates, response_note
from sll_presentation import incident_summary, presentation_policy
from sll_speech import incident_voice
from sll_store import Inbox
from tests.test_sll_client_reliability import IsolatedClientTest, authenticated, sse
from tests.test_sll_desktop_compatibility import capabilities, page
from tests.test_sll_incidents import IDENTIFIER, metadata, projection


def publication(kind="initial", **changes):
    return dict(kind="announcement", title="Aviso", message="Aviso local", priority="notice",
                priority_label="ADVISORY", sender="Operations", id=kind, is_test=True, desktop_all=True,
                incident=metadata(kind=kind, **changes))


class ServerDeliveryTests(IsolatedClientTest):
    def test_operations_keep_separate_receipts_and_are_never_legacy_cancellations(self):
        worker = self.worker()
        for i, kind in enumerate(("initial", "update", "escalation", "all_clear"), 1):
            event = publication(kind, sequence=i, language_variant="es-mx")
            self.assertTrue(worker._accept_payload(event, json.dumps(event), kind))
        history = self.instance.inbox.history()
        self.assertEqual(len(history), 4)
        for record in history:
            payload = record["payload"]
            self.assertEqual(payload["incident_kind"], record["event_id"])
            self.assertEqual(payload["sender"], "Operations")
            self.assertIn("es-mx", incident_summary(payload))
            self.assertEqual(payload["action"], "notify")
            self.assertEqual(record["state"], "pending")
            self.assertEqual(presentation_policy(payload).priority, 0)
        self.assertEqual(len(self.instance.inbox.pending_receipts(self.namespace)), 4)

    def test_ordinary_warning_and_critical_priorities(self):
        for severity, priority in (("critical", 0), ("warning", 1), ("information", 3)):
            alert = client.extract_alert(publication(severity=severity), "")
            self.assertEqual(presentation_policy(alert).priority, priority)

    def test_unrecognized_metadata_stays_readable_without_workflow_or_voice_override(self):
        for event in (publication(schema=2), publication(is_test=False), publication(sequence=251)):
            alert = client.extract_alert(event, "")
            self.assertEqual(alert.body, "Aviso local")
            self.assertEqual((alert.response_incident_id, alert.incident_kind, alert.incident_locale), ("", "", ""))
            self.assertFalse(presentation_policy(alert).persistent)

    def test_stream_supports_a_long_single_line_weather_record(self):
        event = dict(id="weather", kind="alert", description="x" * 75000, desktop_all=True, severity="Extreme")
        wire = authenticated("@sls:empty") + sse("notification", event, "weather")
        self.assertTrue(self.worker()._consume_stream(io.BytesIO(wire))[0])
        self.assertEqual(self.instance.inbox.history()[0]["payload"]["body"], event["description"])

    def test_disabled_reconnect_applies_to_polling_as_well_as_streaming(self):
        self.instance.config["endpoints"][0]["reconnect_automatically"] = False
        worker = self.worker()
        with mock.patch.object(client, "fetch_endpoint", side_effect=OSError("offline")) as fetch, \
                mock.patch.object(worker.stop_event, "wait", return_value=True) as wait:
            worker.run()
        wait.assert_called_once_with()
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(self.instance.transport_statuses[0][0], "DISCONNECTED")

    def test_feed_validator_is_retained_only_for_complete_continuous_pages(self):
        etag = '"sls-feed-v1-' + "a"*64 + '"'
        worker = self.worker()
        first_page = page("first")
        first_page["has_more"] = True
        replies = iter([page("tail", transport_capabilities=capabilities()), page("tail", unchanged=True),
                        first_page, page("last"), OSError("offline"), page("fresh"), page("reset", cursor_gap=True),
                        page("reset")])
        headers = []
        def fetch(url, sent, *, response_headers, **kwargs):
            headers.append(sent.get("If-None-Match"))
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            response_headers["ETag"] = etag
            return reply, "", client.time.time()
        with mock.patch.object(client, "fetch_endpoint", side_effect=fetch), \
             mock.patch.object(worker.stop_event, "wait", side_effect=[False]*6+[True]):
            worker.run()
        self.assertEqual(headers, [None, etag, etag, None, etag, None, etag, None])

    def test_only_server_feed_etags_are_recognized(self):
        valid = '"sls-feed-v1-' + "c"*64 + '"'
        for value in (valid, '"other"', "", valid + "\n"):
            incoming = io.BytesIO(b'{"ok":true,"events":[]}')
            incoming.headers = {"ETag": value, "Content-Type": "application/json"}
            out = {}
            with mock.patch.object(client, "build_http_opener") as build:
                build.return_value.open.return_value = incoming
                client.fetch_endpoint("https://pbx.example.test", response_headers=out)
            self.assertEqual(out.get("ETag"), valid if value == valid else None)

    def test_search_finds_older_unicode_records_and_scopes_pending_to_profile(self):
        store = self.instance.inbox
        for name in ("one", "two"):
            store.receive(name, "older", {"title": "École", "test_only": True, "response_incident_id": IDENTIFIER})
        for i in range(5):
            store.receive("one", str(i), {"title": "Notice", "test_only": False})
        store.begin_human_response("two", IDENTIFIER, "received")
        first, more = store.history_page(limit=5)
        second, last = store.history_page(limit=5, offset=5)
        self.assertTrue(more)
        self.assertFalse(last)
        self.assertEqual(len(first+second), 7)
        self.assertEqual(len(store.history_page("TEST")[0]), 2)
        pending, _ = store.history_page("éCOLE", pending_only=True)
        self.assertEqual([r["namespace"] for r in pending], ["two"])

    def test_failed_preflight_does_not_create_a_retry_for_an_unsent_request(self):
        check = mock.Mock(side_effect=ValueError("Profile changed"))
        request = mock.Mock()
        api = IncidentClient(request, self.instance.inbox, "one", "desktop-1", IDENTIFIER, preflight=check)
        with self.assertRaisesRegex(ValueError, "Profile changed"):
            api.respond("safe")
        request.assert_not_called()
        self.assertIsNone(api.pending())


class ParticipantTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "inbox.db"
        self.request = mock.Mock()

    def open_client(self):
        store = Inbox(self.path)
        self.addCleanup(store.close)
        return IncidentClient(self.request, store, "one", "desktop-1", IDENTIFIER,
                              protect=lambda text: "fixture:" + text[::-1], unprotect=lambda text: text[8:][::-1],
                              expected_test=True)

    def test_response_note_boundaries_and_plain_text(self):
        self.assertEqual(response_note(" \r\nLocations\tA\nB "), "Locations\tA\nB")
        self.assertEqual(len(response_note("✓"*500)), 500)
        for note in ("a"*501, "\0", "\x7f", "\ud800", 1):
            with self.subTest(note=repr(note)[:15]), self.assertRaises(ValueError):
                response_note(note)

    def test_retry_after_restart_preserves_original_note_and_clears_it_on_confirmation(self):
        api = self.open_client()
        note = "Piso 2\nSalida norte"
        self.request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            api.respond("needs_assistance", note)
        original = self.request.call_args.args[2]
        self.assertNotIn(note, str(api.inbox.pending_human_response("one", IDENTIFIER)))
        api.inbox.close()
        api = self.open_client()
        self.assertEqual(api.pending()["note"], note)
        with self.assertRaises(ValueError):
            api.respond("needs_assistance", "Changed note")
        self.assertEqual(self.request.call_count, 1)
        self.request.side_effect = None
        self.request.return_value = projection(response={"response": "needs_assistance", "note": note})
        api.respond("needs_assistance", note)
        self.assertEqual(self.request.call_args.args[2], original)
        self.assertIsNone(api.pending())
        self.assertEqual(api.inbox.db.execute("SELECT protected_note FROM human_response_requests").fetchone()[0], "")

    def test_old_pending_response_migrates_without_changing_its_request_id(self):
        db = sqlite3.connect(self.path)
        db.execute("""CREATE TABLE human_response_requests (request_id TEXT PRIMARY KEY,
            namespace TEXT, incident_id TEXT, response TEXT, created REAL, confirmed REAL)""")
        db.execute("INSERT INTO human_response_requests VALUES(?,?,?, ?,0,NULL)", ("f"*32, "one", IDENTIFIER, "safe"))
        db.commit()
        db.close()
        api = self.open_client()
        self.request.return_value = projection(response={"response": "safe", "note": ""})
        api.respond("safe")
        self.assertEqual(self.request.call_args.args[2]["request_id"], "f"*32)
        self.assertNotIn("note", self.request.call_args.args[2])

    def test_failed_confirmation_keeps_note_and_request(self):
        api = self.open_client()
        for data in (projection(response={"response": "safe", "note": "other"}),
                     projection(is_test=False, response={"response": "safe", "note": "original"})):
            self.request.return_value = data
            with self.assertRaises(ValueError):
                api.respond("safe", "original")
            self.assertEqual(api.pending()["note"], "original")

    def test_participant_view_orders_only_queued_updates_and_omits_private_fields(self):
        first = dict(kind="initial", sequence=1, message="First", state="queued", actor="omitted")
        latest = dict(first, kind="update", sequence=2, language_variant="de-de", message="Zweite")
        events = [first, latest, dict(first, state="uncertain", kind="all_clear"), dict(first, kind="escalation"),
                  None, dict(first, state="awaiting_approval"), dict(first, message=[])]
        self.assertEqual(participant_updates(events), ["2. Update (de-de)\nZweite", "1. Initial alert\nFirst"])
        self.assertEqual(participant_updates([first]*251), [])

    def test_voice_follows_supported_installed_incident_language_only(self):
        selected = "en_US-amy-low"
        for locale, expected in (("es-mx", "es_ES-davefx-medium"), ("de", "de_DE-thorsten-low"),
                                 ("pt-pt", "pt_BR-faber-medium"), ("fr-ca", "fr_FR-siwis-medium"),
                                 ("en-us", selected), ("", selected), ("it", selected)):
            self.assertEqual(incident_voice({"incident_locale": locale}, selected, lambda v: v), expected)
        self.assertEqual(incident_voice({"incident_locale": "es-mx"}, selected,
                         lambda v: selected if v == selected else "en_US-lessac-low"), selected)
