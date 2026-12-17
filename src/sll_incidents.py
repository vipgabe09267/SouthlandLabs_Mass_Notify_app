"""Explicit desktop self-responses using the PBX's recipient-authorized contract."""
from __future__ import annotations

import queue
import re
import threading
from datetime import datetime


RESPONSES = {"received": "I have read this", "safe": "I am safe", "needs_assistance": "I need assistance"}
SERVER_RESPONSE_LABELS = {**RESPONSES, "missing": "Operator marked this participant missing"}
INCIDENT_KINDS = {"initial": "Initial alert", "update": "Update", "all_clear": "All-clear", "escalation": "Escalation"}
NOTE_LIMIT = 500


def incident_locale(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8}){0,3}", value) else ""


def response_note(value: str) -> str:
    if not isinstance(value, str) or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", value):
        raise ValueError("Use plain text for the response note.")
    note = value.strip(" \t\r\n")
    if len(note) > NOTE_LIMIT:
        raise ValueError("Shorten the note to 500 characters or fewer.")
    return note


def participant_updates(value: object) -> list[str]:
    """Render only queued, recipient-specific operations. A draft or uncertain
    all-clear must never appear as an instruction to the participant."""
    if not isinstance(value, list) or len(value) > 250:
        return []
    lines = []
    for item in value:
        if not isinstance(item, dict) or item.get("state") != "queued":
            continue
        kind, sequence, message = item.get("kind"), item.get("sequence"), item.get("message")
        if (kind not in ("initial", "update", "all_clear") or type(sequence) is not int
                or not 1 <= sequence <= 250 or not isinstance(message, str) or not 0 < len(message) <= 500):
            continue
        heading = f"{sequence}. {INCIDENT_KINDS[kind]}"
        locale = incident_locale(item.get("language_variant"))
        if locale:
            heading += f" ({locale})"
        stamp = item.get("claimed_at")
        if isinstance(stamp, str) and 0 < len(stamp) <= 100:
            try:
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if when.tzinfo:
                    heading += when.astimezone().strftime("  \u00b7  %b %d, %Y %H:%M %Z")
            except (OSError, OverflowError, ValueError):
                pass
        lines.append((sequence, heading + "\n" + message))
    return [line for _, line in sorted(lines, reverse=True)]


def incident_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"inc_[a-f0-9]{32}", value):
        raise ValueError("Invalid incident identifier")
    return value


def response_incident(payload: object) -> str:
    """Only the explicit schema-1 incident object enables human-response UI.

    Unknown future metadata leaves the announcement readable. This metadata
    never cancels, supersedes, or acknowledges the notification itself.
    """
    metadata = payload.get("incident") if isinstance(payload, dict) else None
    if (not isinstance(metadata, dict) or type(metadata.get("schema")) is not int
            or metadata["schema"] != 1 or type(metadata.get("sequence")) is not int
            or not 1 <= metadata["sequence"] <= 250
            or not isinstance(metadata.get("kind"), str)
            or metadata.get("kind") not in INCIDENT_KINDS
            or not isinstance(metadata.get("severity"), str)
            or metadata.get("severity") not in {"information", "warning", "critical"}
            or type(metadata.get("is_test")) is not bool
            or type(payload.get("is_test")) is not bool
            or payload["is_test"] != metadata["is_test"]):
        return ""
    try:
        return incident_id(metadata.get("incident_id"))
    except ValueError:
        return ""


def validate_projection(value: object, expected_id: str, username: str) -> dict:
    if (not isinstance(value, dict) or value.get("ok") is not True
            or value.get("success") is not True or type(value.get("schema")) is not int
            or value["schema"] != 1 or value.get("id") != expected_id
            or value.get("state") not in ("open", "closed", "planned", "missed")
            or type(value.get("is_test")) is not bool):
        raise ValueError("The PBX did not confirm authorized incident details")
    person = value.get("person")
    if not isinstance(person, dict) or person.get("desktop_username") != username:
        raise ValueError("The PBX returned an incident for a different desktop")
    title = value.get("title")
    if not isinstance(title, str) or len(title) > 500:
        raise ValueError("Invalid incident title")
    response = value.get("response")
    if response is not None and (not isinstance(response, dict)
            or not isinstance(response.get("response"), str) or response["response"] not in SERVER_RESPONSE_LABELS):
        raise ValueError("The PBX returned an unsupported human response")
    # The participant view is kept in memory only. Discard roster and actor data.
    return {"id": expected_id, "title": title, "state": value["state"],
            "updates": participant_updates(value.get("updates")),
            "is_test": value["is_test"], "response": response.get("response", "") if response else ""}


class IncidentClient:
    def __init__(self, request, inbox, namespace: str, username: str, identifier: str, *,
                 protect=None, unprotect=None, preflight=None, expected_test=None):
        self.request, self.inbox, self.namespace, self.username = request, inbox, namespace, username
        self.identifier = incident_id(identifier)
        self.protect, self.unprotect = protect, unprotect
        self.preflight = preflight
        self.expected_test = expected_test

    def _projection(self, value):
        projection = validate_projection(value, self.identifier, self.username)
        if self.expected_test is not None and projection["is_test"] is not self.expected_test:
            raise ValueError("The PBX returned a different drill status. Check the incident before responding.")
        return projection

    def details(self) -> dict:
        value = self.request("GET", "/api/sipnotify/desktop/incident?incident_id=" + self.identifier, None)
        return self._projection(value)

    def _note(self, request: dict) -> str:
        sealed = request.get("protected_note", "")
        if not sealed:
            return ""
        note = self.unprotect(sealed) if self.unprotect else ""
        if not note:
            raise ValueError("Windows could not open the saved response note.")
        return response_note(note)

    def pending(self) -> dict | None:
        saved = self.inbox.pending_human_response(self.namespace, self.identifier)
        if not saved:
            return None
        return {"request_id": saved["request_id"], "response": saved["response"], "note": self._note(saved)}

    def respond(self, response: str, note: str = "") -> dict:
        if response not in RESPONSES:
            raise ValueError("Unsupported incident response")
        note = response_note(note)
        if self.preflight:
            self.preflight()
        saved = self.inbox.pending_human_response(self.namespace, self.identifier)
        if saved:
            if self._note(saved) != note:
                raise ValueError("Retry the saved unconfirmed response with its original note.")
            protected = saved["protected_note"]
        else:
            protected = self.protect(note) if note and self.protect else ""
            if note and not protected:
                raise ValueError("Windows could not protect the response note.")
        # Save the exact request before network I/O. Only deliberate retries
        # resend it; no background worker replays a person's safety response.
        request = self.inbox.begin_human_response(self.namespace, self.identifier, response, protected_note=protected)
        body = {
            "incident_id": self.identifier, "request_id": request["request_id"], "response": response,
        }
        if note:
            body["note"] = note
        value = self.request("POST", "/api/sipnotify/desktop/incident/respond", body)
        projection = self._projection(value)
        if projection["response"] != response or value["response"].get("note", "") != note:
            raise ValueError("The PBX has not confirmed this human response; retry the saved request")
        self.inbox.confirm_human_response(request["request_id"])
        return projection


class IncidentResponseWindow:
    """Network calls stay on one worker; every widget update stays on Tk."""
    def __init__(self, root, client: IncidentClient):
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText
        from sll_windowing import fit_window, ScrollableBody
        from sll_theme import configure_theme, configure_text, MUTED

        self.client = client
        self.events = queue.Queue(maxsize=1)
        self.busy = False
        self.projection = None
        self.window = tk.Toplevel(root)
        self.window.withdraw()
        configure_theme(self.window)
        self.window.title("Incident response")
        self.window.attributes("-topmost", True)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        footer = ttk.Frame(self.window, padding=(16, 8, 16, 12))
        footer.pack(side="bottom", fill="x")
        self.refresh = ttk.Button(footer, text="Refresh", command=self.load)
        self.refresh.pack(side="left")
        ttk.Button(footer, text="Close", command=self.close).pack(side="right")
        self.scroll = ScrollableBody(self.window)
        self.scroll.pack(fill="both", expand=True)
        body = ttk.Frame(self.scroll.content, padding=(16, 14, 16, 4))
        body.pack(fill="both", expand=True)
        self.heading = ttk.Label(body, text="Checking your incident assignment...", wraplength=480,
                                 font=("Segoe UI", 13, "bold"))
        self.heading.pack(fill="x", pady=(0, 6))
        self.status = tk.StringVar(value="Loading authorized incident details from the PBX.")
        status_label = ttk.Label(body, textvariable=self.status, wraplength=480)
        status_label.pack(fill="x", pady=(0, 12))
        def resize(event):
            for label in (self.heading, status_label):
                label.configure(wraplength=max(200, event.width - 40))
        self.scroll.canvas.bind("<Configure>", resize, add="+")
        ttk.Label(body, text="Incident updates", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.updates = ScrolledText(body, wrap="word", width=1, height=6, font="TkTextFont", state="disabled")
        configure_text(self.updates)
        self.updates.pack(fill="x", pady=(4, 12))
        self.note_label = tk.StringVar(value="Optional note for the PBX")
        ttk.Label(body, textvariable=self.note_label, foreground=MUTED).pack(anchor="w")
        self.note = ScrolledText(body, wrap="word", width=1, height=3, font="TkTextFont", state="disabled")
        configure_text(self.note)
        self.note.pack(fill="x", pady=(4, 10))
        self.note.bind("<<Modified>>", self._note_changed)
        self.buttons = {}
        for value, label in RESPONSES.items():
            button = ttk.Button(body, text=label, command=lambda value=value: self.submit(value), state="disabled")
            button.pack(fill="x", pady=4)
            self.buttons[value] = button
        fit_window(self.window, (580, 640), minimum=(340, 300))
        self.window.deiconify()
        self.load()
        self.window.after(100, self.poll)

    def _note_changed(self, _event=None):
        if self.note.edit_modified():
            count = len(self.note.get("1.0", "end-1c"))
            self.note_label.set(f"Optional note for the PBX  \u00b7  {count}/{NOTE_LIMIT}")
            self.note.edit_modified(False)

    def _start(self, operation, response=""):
        if self.busy:
            return
        self.busy = True
        self.refresh.configure(state="disabled")
        self.note.configure(state="disabled")
        for button in self.buttons.values():
            button.configure(state="disabled")

        def run():
            try:
                result, error = operation(), ""
            except Exception as exc:
                result, error = None, str(exc)
            self.events.put((result, error, response))
        threading.Thread(target=run, name="IncidentResponse", daemon=True).start()

    def load(self):
        self.status.set("Checking your incident assignment...")
        self._start(self.client.details)

    def submit(self, response):
        if self.busy or self.buttons[response].instate(("disabled",)):
            return
        try:
            note = response_note(self.note.get("1.0", "end-1c"))
        except ValueError as exc:
            self.status.set(str(exc))
            self.scroll.canvas.yview_moveto(0)
            return
        self.status.set("Sending your response to the PBX...")
        self._start(lambda: self.client.respond(response, note), response)

    def poll(self):
        if not self.window.winfo_exists():
            return
        try:
            projection, error, submitted = self.events.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self.refresh.configure(state="normal")
            if projection is not None:
                self.projection = projection
                marker = "DRILL / TEST: " if projection["is_test"] else ""
                self.heading.configure(text=marker + projection["title"])
                self.updates.configure(state="normal")
                self.updates.delete("1.0", "end")
                self.updates.insert("1.0", "\n\n".join(projection["updates"]) or "No published updates.")
                self.updates.configure(state="disabled")
                response = projection["response"]
                confirmed = ("PBX confirmed: " + SERVER_RESPONSE_LABELS[response] + ".") if response else ""
                self.status.set(confirmed or "Choose a response to send to the PBX.")
                if projection["state"] != "open":
                    self.status.set((confirmed + " This incident is " + projection["state"] + ". New responses are unavailable.").strip())
            else:
                if not submitted:
                    self.projection = None
                self.status.set(("Response unconfirmed. " if submitted else "Unable to load incident. ") + error[:300])
            try:
                pending = self.client.pending()
            except Exception:
                pending = None
                self.projection = None
                self.status.set("Saved response state is unavailable. Close this window and review Health.")
            can_answer = bool(self.projection and self.projection["state"] == "open")
            if pending or (submitted and projection):
                self.note.configure(state="normal")
                self.note.delete("1.0", "end")
                if pending:
                    self.note.insert("1.0", pending["note"])
            self.note.configure(state="normal" if can_answer and not pending else "disabled")
            if pending and self.projection:
                self.status.set("Response unconfirmed. Retry sends the same response and note.")
            for response, button in self.buttons.items():
                # An ambiguous request can be retried after closure: the server
                # recognizes duplicate request IDs before rejecting new actions.
                enabled = bool(self.projection and pending["response"] == response) if pending else can_answer
                button.configure(state="normal" if enabled else "disabled",
                                 text=("Retry: " if pending and pending["response"] == response else "") + RESPONSES[response])
            self.scroll.canvas.yview_moveto(0)
        self.window.after(100, self.poll)

    def close(self):
        if self.busy:
            self.status.set("Waiting for the PBX result. The request will remain saved if delivery is unconfirmed.")
            return
        self.window.destroy()
