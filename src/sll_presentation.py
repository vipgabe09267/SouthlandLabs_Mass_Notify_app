"""Bounded, accessible desktop alert presentation.

The caller owns authentication, durable delivery state and network policy. This
module runs on the Tk thread; optional image downloads never touch Tk objects.
Acknowledgments are local callbacks, not claims of a successful server response.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import logging
import math
import queue
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from sll_protocol import notification_priority, notification_expiry, wants_beep
from sll_windowing import fit_window
from sll_theme import configure_theme, configure_text, ERROR, SURFACE
from sll_incidents import INCIDENT_KINDS


LOG = logging.getLogger(__name__)
MAX_PENDING = 128
MAX_HISTORY = 500
MAX_VISIBLE = 2
NONCRITICAL_SECONDS = 120
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
NOTIFICATION_IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP")


def field(alert: Any, name: str, default: Any = "") -> Any:
    return alert.get(name, default) if isinstance(alert, Mapping) else getattr(alert, name, default)


def text(value: Any) -> str:
    return "" if value is None else str(value)


def contrasting_text_color(background: str) -> str:
    """Choose the more readable black/white text for a validated RGB color."""
    channels = [int(background[offset:offset + 2], 16) / 255 for offset in (1, 3, 5)]
    linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
              for value in channels]
    luminance = sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))
    black_contrast = (luminance + .05) / .05
    white_contrast = 1.05 / (luminance + .05)
    return "#000000" if black_contrast >= white_contrast else "#ffffff"


def notification_source(alert: Any) -> Mapping[str, Any]:
    raw = field(alert, "raw", {})
    if not isinstance(raw, Mapping):
        return {}
    for key in ("latest", "latest_alert", "latestAlert", "latest_notification", "notification"):
        if isinstance(raw.get(key), Mapping):
            return raw[key]
    return raw


def explicit_test_mode(alert: Any) -> bool | None:
    """Never infer drills from free-text titles or instructions."""
    source = notification_source(alert)
    if type(source.get("is_test")) is bool:
        return source["is_test"]
    for key in ("test_only", "test", "is_test", "isTest"):
        value = source.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower().strip() in ("true", "false"):
            return value.lower().strip() == "true"
    status = text(source.get("status", "")).lower().strip()
    if status in ("test", "exercise", "drill"):
        return True
    if status in ("actual", "live"):
        return False
    # Some existing PBX test payloads use a structured severity of "Test".
    # Text in a title or message remains insufficient evidence of a drill.
    if text(source.get("severity", field(alert, "severity"))).strip().lower() == "test":
        return True
    return None


def test_marker(alert: Any) -> str:
    mode = explicit_test_mode(alert)
    if mode is True:
        return "TEST / EXERCISE — follow your organization's drill instructions"
    if mode is False:
        return "LIVE ALERT"
    return "ALERT — sender has not specified test or live mode"


def parse_timestamp(value: Any) -> datetime | None:
    """Only compare absolute timestamps; guessing a sender timezone is unsafe."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(text(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def incident_summary(alert: Any) -> str:
    kind = INCIDENT_KINDS.get(field(alert, "incident_kind"))
    if not kind:
        return ""
    return " · ".join(filter(None, (kind, text(field(alert, "severity")).capitalize(),
                                     text(field(alert, "incident_locale")))))


def history_timestamp(item: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    received = item.get("received")
    if isinstance(received, (float, int)):
        try:
            return datetime.fromtimestamp(received).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        except (OverflowError, ValueError, OSError):
            pass
    return text(payload.get("timestamp") or item.get("received_at"))


@dataclass(frozen=True)
class PresentationPolicy:
    priority: int
    persistent: bool
    timeout_seconds: int | None
    effective: datetime | None
    expires: datetime | None
    timing_warning: str = ""


def presentation_policy(alert: Any) -> PresentationPolicy:
    priority = notification_priority(**{key: field(alert, key) for key in
                                       ("severity", "priority", "priority_label", "kind")})
    persistent = priority <= 1
    effective = parse_timestamp(field(alert, "effective"))
    expires = parse_timestamp(field(alert, "expires"))
    # A sender's absolute validity takes precedence over the local routine-popup
    # default, irrespective of severity. Its deadline is checked on every tick.
    timeout_seconds = None if persistent or expires is not None else NONCRITICAL_SECONDS
    timing_warning = ""
    source = notification_source(alert)
    if text(field(alert, "kind")).lower() == "announcement":
        timeout = field(alert, "display_timeout_seconds", None)
        if timeout is None:
            timeout = source.get("display_timeout_seconds")
        if isinstance(timeout, str) and timeout.isdigit() and len(timeout) <= 9:
            timeout = int(timeout)
        absolute = field(alert, "display_expires_at", None) or source.get("display_expires_at")
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout >= 0:
            # This is an absolute server policy. Never restart it on replay,
            # process restart, queue preemption, or a newly authenticated stream.
            timeout_seconds = None
            expires = None if timeout == 0 else parse_timestamp(absolute)
            if timeout > 0 and expires is None:
                timing_warning = "The sender's expiration time is unavailable. Close this notification manually."
        elif absolute:
            timeout_seconds = None
            expires = parse_timestamp(absolute)
            if expires is None:
                timing_warning = "The sender's expiration time is invalid. Close this notification manually."
    deadlines = {key: field(alert, key, None) or source.get(key) for key in
                 ("kind", "created_at", "expires", "display_expires_at", "delivery_expires_at", "display_timeout_seconds")}
    for key in ("created_at", "expires", "display_expires_at", "delivery_expires_at"):
        parsed = parse_timestamp(deadlines[key])
        deadlines[key] = parsed.isoformat() if parsed else None
    absolute_expiry = notification_expiry(deadlines)
    if absolute_expiry is not None:
        expires = datetime.fromtimestamp(absolute_expiry, timezone.utc)
        timeout_seconds = None
        timing_warning = ""
    return PresentationPolicy(priority, persistent, timeout_seconds, effective, expires, timing_warning)


def incident_key(alert: Any) -> str:
    return text(field(alert, "incident_id")).strip()


def revision(alert: Any) -> int | None:
    value = field(alert, "revision", None)
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def can_supersede(new: Any, old: Any) -> bool:
    """Coalesce only explicitly ordered revisions of the same scoped incident."""
    key = incident_key(new)
    new_rev, old_rev = revision(new), revision(old)
    return bool(key and key == incident_key(old) and new_rev is not None
                and old_rev is not None and new_rev > old_rev)


@dataclass
class PendingAlert:
    record_id: str
    alert: Any
    sequence: int
    policy: PresentationPolicy
    status: str = "pending"
    received_at: str = ""
    deadline: float | None = None

    def __post_init__(self):
        if self.policy.expires is not None:
            self.deadline = time.monotonic() + max(0, (self.policy.expires - datetime.now(timezone.utc)).total_seconds())


def ordered_ready(items: Iterable[PendingAlert], now: datetime) -> list[PendingAlert]:
    return sorted((item for item in items
                   if (item.policy.effective is None or item.policy.effective <= now)
                   and (item.policy.expires is None or item.policy.expires > now)),
                  key=lambda item: (item.policy.priority, item.sequence))


def should_play_audio(new_priority: int, active_priority: int | None,
                      now: float, active_until: float) -> bool:
    """Lower-priority or equal-priority sounds cannot interrupt active audio."""
    return active_priority is None or now >= active_until or new_priority < active_priority




class AlertPresenter:
    def __init__(self, root: Any, on_displayed: Callable[[str], Any],
                 on_acknowledged: Callable[[str, str], Any],
                 on_failed: Callable[[str, str], Any], *,
                 play_sound: Callable[[Any], Any] | None = None,
                 stop_sound: Callable[[], Any] | None = None,
                 audio_handler: Callable[..., Any] | None = None,
                 cancel_audio: Callable[[str | None], Any] | None = None,
                 image_loader: Callable[[Any], bytes | None] | None = None,
                 on_state_changed: Callable[[], Any] | None = None,
                 can_display: Callable[[str], bool] | None = None,
                 on_discarded: Callable[[str], Any] | None = None,
                 on_incident_response: Callable[[str], Any] | None = None,
                 history_loader: Callable[..., Any] | None = None,
                 max_pending: int = MAX_PENDING) -> None:
        self.root = root
        self.on_displayed = on_displayed
        self.on_acknowledged = on_acknowledged
        self.on_failed = on_failed
        self.play_sound = play_sound
        self.stop_sound = stop_sound
        self.audio_handler = audio_handler
        self.cancel_audio = cancel_audio
        self.image_loader = image_loader
        self.on_state_changed = on_state_changed
        self.can_display = can_display
        self.on_discarded = on_discarded
        self.max_pending = max(1, max_pending)
        self.pending: dict[str, PendingAlert] = {}
        self.visible: dict[str, _AlertView] = {}
        self.history: deque[PendingAlert] = deque(maxlen=MAX_HISTORY)
        self._sequence = 0
        self._closed = False
        self._critical_active = threading.Event()
        self.on_incident_response = on_incident_response
        self.history_loader = history_loader
        self._draining = False
        self._audio_priority: int | None = None
        self._audio_until = 0.0
        self._audio_record = ""
        self._after_id: Any = self.root.after(250, self._tick)
        self._history_window: Any = None
        self._image_slots = threading.BoundedSemaphore(2)
        self._last_guard_check = 0.0

    @property
    def has_active_critical(self) -> bool:
        # The updater reads this from a worker thread. Only Tk may iterate or
        # mutate the view collection; publish a thread-safe snapshot instead.
        return self._critical_active.is_set()

    @property
    def pending_count(self) -> int:
        return len(self.pending)

    def submit(self, record_id: str, alert: Any) -> bool:
        if self._closed:
            return False
        record_id = text(record_id)
        if not record_id:
            raise ValueError("Durable record ID is required")
        if self.can_display is not None and not self.can_display(record_id):
            self.discard(record_id)
            return True
        if record_id in self.pending or record_id in self.visible:
            return True
        if any(item.record_id == record_id for item in self.history):
            return True
        current = list(self.pending.values()) + [view.item for view in self.visible.values()]
        policy = presentation_policy(alert)
        superseded = [item for item in current if can_supersede(alert, item.alert)]
        for item in current + list(self.history):
            if can_supersede(item.alert, alert):
                return self._terminal(PendingAlert(record_id, alert, self._sequence,
                                                   policy), "superseded")
        if policy.expires is not None and policy.expires <= datetime.now(timezone.utc):
            return self._terminal(PendingAlert(record_id, alert, self._sequence, policy), "expired")
        for item in superseded:
            if not self._finish(item.record_id, "superseded"):
                return False
        current = list(self.pending.values()) + [view.item for view in self.visible.values()]
        if len(current) >= self.max_pending:
            lower_priority = [item for item in current if item.policy.priority > policy.priority]
            if not lower_priority or self.on_discarded is None:
                return False  # Caller retains this item in its durable inbox.
            # Release only a less important record. Among the least important,
            # release a queued item before an already visible one, then prefer
            # the newest item so earlier notifications keep their FIFO position.
            displaced = max(lower_priority, key=lambda item: (
                item.policy.priority, item.record_id in self.pending, item.sequence))
            self.discard(displaced.record_id)
        self._sequence += 1
        item = PendingAlert(record_id, alert, self._sequence, policy,
                            received_at=datetime.now(timezone.utc).isoformat())
        self.pending[record_id] = item
        self._drain()
        return True

    def cancel(self, incident_id: str) -> None:
        if not incident_id:
            return
        matches = [item.record_id for item in self.pending.values() if incident_key(item.alert) == incident_id]
        matches += [key for key, view in self.visible.items() if incident_key(view.item.alert) == incident_id]
        for key in matches:
            self._finish(key, "cancelled")
        self._drain()

    def discard(self, record_id: str) -> None:
        """Release a presenter slot without a new ACK or terminal-state write.

        The store owns delivery state. on_discarded releases the caller's scheduled
        bookkeeping, allowing displaced lower-priority records to be retried.
        Records retired by storage stay retired; active records stay pending.
        """
        self.pending.pop(record_id, None)
        view = self.visible.pop(record_id, None)
        if view is not None:
            view.close()
        if self._audio_record == record_id:
            self._stop_audio()
        if self.cancel_audio:
            self.cancel_audio(record_id)
        if self.on_discarded:
            self.on_discarded(record_id)
        self._changed()

    def _discard_inactive(self) -> None:
        if self.can_display is None:
            return
        for record_id in list(self.pending) + list(self.visible):
            if not self.can_display(record_id):
                self.discard(record_id)

    def _changed(self) -> None:
        if any(view.item.policy.persistent for view in self.visible.values()):
            self._critical_active.set()
        else:
            self._critical_active.clear()
        if self.on_state_changed and not self._closed:
            self.root.after_idle(self.on_state_changed)

    def _remember(self, item: PendingAlert) -> None:
        # Durable history belongs to the inbox; keep a small text-only UI cache.
        keys = ("title", "body", "description", "area", "incident_id", "revision", "severity", "kind")
        cached_alert = {key: field(item.alert, key) for key in keys}
        self.history.append(PendingAlert(item.record_id, cached_alert, item.sequence,
                                         item.policy, item.status, item.received_at))

    def _terminal(self, item: PendingAlert, status: str) -> bool:
        item.status = status
        try:
            self.on_acknowledged(item.record_id, status)
        except Exception as exc:
            # Do not claim a response was saved when its durable callback failed.
            LOG.exception("Unable to persist alert state %s", item.record_id)
            self.on_failed(item.record_id, f"Unable to persist {status}: {exc}")
            return False
        self._remember(item)
        self._changed()
        return True

    def _finish(self, record_id: str, status: str) -> bool:
        if self.can_display is not None and not self.can_display(record_id):
            self.discard(record_id)
            return True
        view = self.visible.get(record_id)
        item = view.item if view else self.pending.get(record_id)
        if item is None:
            return False
        try:
            self.on_acknowledged(record_id, status)
        except Exception as exc:
            LOG.exception("Unable to persist alert state %s", record_id)
            if view:
                view.status_var.set("Unable to save this response. The alert remains open; try again.")
            self.on_failed(record_id, f"Unable to persist {status}: {exc}")
            return False
        self.visible.pop(record_id, None)
        self.pending.pop(record_id, None)
        if view:
            view.close()
        if self._audio_record == record_id:
            self._stop_audio()
        if self.cancel_audio:
            self.cancel_audio(record_id)
        item.status = status
        self._remember(item)
        self._changed()
        return True

    def _respond(self, record_id: str, status: str) -> None:
        self._finish(record_id, status)
        self._drain()

    def _stop_audio(self) -> None:
        if self.stop_sound:
            try:
                self.stop_sound()
            except Exception:
                LOG.exception("Unable to stop alert audio")
        self._audio_priority = None
        self._audio_until = 0.0
        self._audio_record = ""

    def _play_audio(self, item: PendingAlert, view: _AlertView) -> None:
        if self.audio_handler:
            expires = item.policy.expires.timestamp() if item.policy.expires else None
            if item.policy.timeout_seconds:
                local_expiry = time.time() + item.policy.timeout_seconds
                expires = min(expires, local_expiry) if expires else local_expiry
            self.audio_handler(item.record_id, item.alert, item.policy.priority, expires)
            return
        if not self.play_sound or not wants_beep(field(item.alert, "beep", True)):
            return
        now = time.monotonic()
        if not should_play_audio(item.policy.priority, self._audio_priority, now, self._audio_until):
            view.status_var.set("Another alert's audio is playing. Read the instructions below.")
            return
        try:
            duration = self.play_sound(item.alert)
            # A playback adapter may report the validated sound's duration.
            duration = float(duration) if isinstance(duration, (int, float)) else 30.0
            if not math.isfinite(duration):
                duration = 30.0
            self._audio_priority = item.policy.priority
            self._audio_until = now + max(1.0, min(duration, 300.0))
            self._audio_record = item.record_id
        except Exception:
            LOG.exception("Alert audio failed")
            view.status_var.set("Alert sound could not play. Read the instructions below.")

    def _drain(self) -> None:
        if self._closed or self._draining:
            return
        self._draining = True
        try:
            now = datetime.now(timezone.utc)
            for item in list(self.pending.values()):
                if ((item.policy.expires and item.policy.expires <= now)
                        or (item.deadline is not None and item.deadline <= time.monotonic())):
                    self._finish(item.record_id, "expired")
            ready = ordered_ready(self.pending.values(), now)
            if self.can_display is not None:
                for item in ready:
                    if not self.can_display(item.record_id):
                        self.discard(item.record_id)
                ready = [item for item in ready if item.record_id in self.pending]
            if not ready:
                return
            candidate = ready[0]
            critical = [view for view in self.visible.values() if view.item.policy.persistent]
            if candidate.policy.persistent:
                if critical and candidate.policy.priority >= critical[0].item.policy.priority:
                    return
                # Suspend visible items without treating them as acknowledged.
                for key, view in list(self.visible.items()):
                    self.visible.pop(key)
                    self.pending[key] = view.item
                    view.close()
                self._stop_audio()
                if self.cancel_audio:
                    self.cancel_audio(None)
                ready = [candidate]
            elif critical:
                return
            for item in ready[:max(0, MAX_VISIBLE - len(self.visible))]:
                if item.policy.persistent and self.visible:
                    break
                self.pending.pop(item.record_id, None)
                view = None
                try:
                    view = _AlertView(self, item, len(self.visible))
                    self.visible[item.record_id] = view
                    self.on_displayed(item.record_id)
                    item.status = "displayed"
                    self._play_audio(item, view)
                    self._changed()
                except Exception as exc:
                    self.visible.pop(item.record_id, None)
                    if view:
                        view.close()
                    LOG.exception("Unable to present alert %s", item.record_id)
                    self.on_failed(item.record_id, text(exc))
                    # Durable inbox remains responsible for retry after failure.
        finally:
            self._draining = False
            self._changed()

    def _tick(self) -> None:
        if self._closed:
            return
        try:
            now = datetime.now(timezone.utc)
            monotonic_now = time.monotonic()
            if monotonic_now - self._last_guard_check >= 1.0:
                self._discard_inactive()
                self._last_guard_check = monotonic_now
            for key, view in list(self.visible.items()):
                view.poll_image()
                policy = view.item.policy
                if ((policy.expires and policy.expires <= now)
                        or (view.item.deadline is not None and view.item.deadline <= monotonic_now)):
                    self._finish(key, "expired")
                elif policy.timeout_seconds and monotonic_now - view.shown_at >= policy.timeout_seconds:
                    self._finish(key, "dismissed")
            self._drain()
            for view in self.visible.values():
                view.queue_var.set(f"{self.pending_count} additional notification(s) waiting" if self.pending_count else "")
        except Exception:
            LOG.exception("Alert presentation tick failed")
        finally:
            if not self._closed:
                self._after_id = self.root.after(250, self._tick)

    def show_history(self, records: Iterable[Mapping[str, Any]] | None = None) -> None:
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText

        if self._history_window is not None and self._history_window.winfo_exists():
            self._history_window.destroy()
        window = tk.Toplevel(self.root)
        self._history_window = window
        window.title("Southland Labs Mass Notify — Notification history")
        configure_theme(window)
        if self.visible:
            window.attributes("-topmost", True)
        fit_window(window, (850, 600), minimum=(420, 300))
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)
        search = tk.StringVar()
        loader = self.history_loader if records is None else None
        pending_only = tk.BooleanVar()
        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="Search history").pack(side="left")
        if loader:
            ttk.Checkbutton(toolbar, text="Unconfirmed only", variable=pending_only).pack(side="right")
        entry = ttk.Entry(frame, textvariable=search)
        entry.pack(fill="x", pady=(4, 8))
        footer = ttk.Frame(frame)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        navigation = ttk.Frame(frame)
        navigation.pack(side="bottom", fill="x", pady=(6, 0))
        results = ttk.Frame(frame)
        results.pack(fill="both", expand=True)
        rows = tk.Listbox(results, height=3, exportselection=False)
        scrollbar = ttk.Scrollbar(results, command=rows.yview)
        rows.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        rows.pack(fill="both", expand=True)
        count = tk.StringVar()
        ttk.Label(navigation, textvariable=count).pack(side="left")
        details = ScrolledText(frame, wrap="word", height=3, font="TkTextFont")
        configure_text(details)
        details.pack(fill="both", expand=True, pady=(8, 0))
        response_button = None
        if self.on_incident_response:
            def respond_selected():
                selection = rows.curselection()
                if selection and (record_id := filtered[selection[0]][2]):
                    self.on_incident_response(record_id)
            response_button = ttk.Button(footer, text="Respond to incident", command=respond_selected, state="disabled")
            response_button.pack(side="left")
        if loader:
            source = []
        elif records is None:
            items = list(self.history) + list(self.pending.values()) + [view.item for view in self.visible.values()]
            source = [{"record_id": item.record_id, "title": field(item.alert, "title"),
                       "body": field(item.alert, "body") or field(item.alert, "description"),
                       "status": item.status, "timestamp": item.received_at,
                       "area": field(item.alert, "area")} for item in reversed(items)]
        else:
            source = list(records)[:MAX_HISTORY]

        def describe(item: Mapping[str, Any]) -> tuple[str, str, str]:
            payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else item
            name = text(payload.get("source_name") or payload.get("source_endpoint"))
            state = text(item.get("status") or item.get("state"))
            title = text(payload.get("title")) or "Notification"
            marker = "TEST" if payload.get("test_only") or explicit_test_mode(payload) is True else ""
            pending = "Unconfirmed" if item.get("unconfirmed") else ""
            summary = incident_summary(payload)
            stamp = history_timestamp(item, payload)
            sender = text(payload.get("sender"))
            label = " · ".join(part for part in (pending, marker, summary, title, name, stamp) if part)
            details_text = "\n\n".join(dict.fromkeys(part for part in (
                marker, summary, title, name, ("From " + sender) if sender else "", stamp,
                ("Local status: " + state.replace("_", " ")) if state else "",
                "Incident response unconfirmed" if pending else "", text(payload.get("area")),
                text(payload.get("body") or payload.get("message")), text(payload.get("description")),
                text(payload.get("instructions"))) if part))
            record_id = text(item.get("record_id")) if payload.get("response_incident_id") else ""
            return label, details_text, record_id

        filtered: list[tuple[str, str, str]] = []
        offset = 0
        page_size = 100

        def select(_event: Any = None) -> None:
            selection = rows.curselection()
            _label, body, record_id = filtered[selection[0]] if selection else ("", "", "")
            if response_button is not None:
                response_button.configure(state="normal" if record_id else "disabled")
            details.configure(state="normal")
            details.delete("1.0", "end")
            details.insert("1.0", body)
            details.configure(state="disabled")

        def refresh(start=0) -> None:
            nonlocal offset, source
            needle = search.get().strip().casefold()
            if loader:
                offset = max(start, 0)
                source, more = loader(needle, offset=offset, pending_only=pending_only.get(), limit=page_size)
                previous.configure(state="normal" if offset else "disabled")
                following.configure(state="normal" if more else "disabled")
            filtered[:] = [(label, body, record_id)
                           for label, body, record_id in map(describe, source) if loader or needle in body.casefold()]
            rows.delete(0, "end")
            if filtered:
                rows.insert("end", *(item[0] for item in filtered))
                rows.selection_set(0)
            count.set(f"{offset+1}–{offset+len(filtered)}" if filtered else "No matches")
            select()

        if loader:
            following = ttk.Button(navigation, text="Next", command=lambda: refresh(offset + page_size))
            previous = ttk.Button(navigation, text="Previous", command=lambda: refresh(offset - page_size))
            following.pack(side="right")
            previous.pack(side="right", padx=6)
            ttk.Button(footer, text="Refresh", command=lambda: refresh(offset)).pack(side="right")
            pending_only.trace_add("write", lambda *_: refresh())
        rows.bind("<<ListboxSelect>>", select)
        search.trace_add("write", lambda *_: refresh())
        window.bind("<Escape>", lambda _event: window.destroy())
        refresh()
        entry.focus_set()

    def shutdown(self) -> None:
        self._closed = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                LOG.debug("Presentation timer already stopped", exc_info=True)
        self._stop_audio()
        if self.cancel_audio:
            self.cancel_audio(None)
        for view in list(self.visible.values()):
            view.close()
        self.visible.clear()
        self._critical_active.clear()
        self.pending.clear()
        if self._history_window is not None:
            try:
                self._history_window.destroy()
            except Exception:
                LOG.debug("History window already closed", exc_info=True)


class _AlertView:
    def __init__(self, presenter: AlertPresenter, item: PendingAlert, offset: int) -> None:
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText

        self.presenter, self.item = presenter, item
        self.shown_at = time.monotonic()
        self.closed = False
        self._image_queue: queue.Queue[Any] = queue.Queue(maxsize=1)
        self._image_ref: Any = None
        self.window = tk.Toplevel(presenter.root)
        self.window.withdraw()
        configure_theme(self.window)
        try:
            self.window.title(text(field(item.alert, "title")) or "Southland Labs Mass Notify")
            self.window.resizable(True, True)
            self.visual_notification = bool(field(item.alert, "image_url"))
            self._image_source: Any = None
            self._rendered_size: tuple[int, int] | None = None
            frame = ttk.Frame(self.window, padding=16)
            frame.pack(fill="both", expand=True)
            # Reserve the footer before allocating any space to message content.
            footer = ttk.Frame(frame)
            footer.pack(side="bottom", fill="x")
            if field(item.alert, "response_incident_id") and getattr(presenter, "on_incident_response", None):
                ttk.Button(footer, text="Respond to incident",
                           command=lambda: presenter.on_incident_response(item.record_id)).pack(
                               side="bottom", anchor="w", pady=(8, 0))
            controls = ttk.Frame(footer)
            controls.pack(side="bottom", fill="x", pady=(12, 0))
            controls.columnconfigure(2, weight=1)
            details_button = ttk.Button(controls, text="Details", command=self.show_details)
            history_button = ttk.Button(controls, text="History", command=presenter.show_history)
            self.read_label = ("I have read this announcement" if text(field(item.alert, "kind")).lower() == "announcement"
                               else "I have read this alert")
            self.ack = ttk.Button(controls, text=self.read_label if item.policy.persistent else "Dismiss",
                                  style="Accent.TButton",
                                  command=lambda: presenter._respond(item.record_id,
                                      "acknowledged" if item.policy.persistent else "dismissed"))

            def arrange_controls(width: int) -> None:
                required = sum(button.winfo_reqwidth() for button in (details_button, history_button, self.ack)) + 16
                stacked = width < required
                self.ack.grid(row=0, column=0 if stacked else 2, columnspan=3 if stacked else 1,
                              sticky="e", pady=(0, 6 if stacked else 0))
                details_button.grid(row=int(stacked), column=0, sticky="w", padx=(0, 8))
                history_button.grid(row=int(stacked), column=1, sticky="w", padx=(0, 8))

            arrange_controls(760)
            controls.bind("<Configure>", lambda event: arrange_controls(event.width))
            self.status_var = tk.StringVar()
            self.queue_var = tk.StringVar()
            messages = ttk.Frame(footer)
            messages.pack(fill="x")
            messages.columnconfigure(0, weight=1)
            self.status_label = ttk.Label(messages, textvariable=self.status_var, wraplength=690)
            queue_label = ttk.Label(messages, textvariable=self.queue_var, wraplength=690)
            for row, variable, label in ((0, self.status_var, self.status_label), (2, self.queue_var, queue_label)):
                label.grid(row=row, column=0, sticky="ew", pady=(4, 0))
                label.grid_remove()

                def show_message(*_args, variable=variable, label=label):
                    if variable.get():
                        label.grid()
                    else:
                        label.grid_remove()

                variable.trace_add("write", show_message)
            wrapped_labels = [self.status_label, queue_label]
            if item.policy.timing_warning:
                warning = ttk.Label(messages, text=item.policy.timing_warning, wraplength=690)
                warning.grid(row=1, column=0, sticky="ew", pady=(4, 0))
                wrapped_labels.append(warning)
            header = ttk.Frame(frame)
            header.pack(fill="x")
            context = " · ".join(part for part in (text(field(item.alert, "source_name")),
                                                  text(field(item.alert, "sender"))) if part)
            if context:
                origin_label = ttk.Label(header, text="PBX: " + " ".join(context.split()))
                origin_label.pack(fill="x", pady=(0, 4))
            urgency = "URGENT" if item.policy.priority <= 1 else "Regular"
            self.urgency_label = ttk.Label(header,
                text=" · ".join(filter(None, (urgency, incident_summary(item.alert)))),
                font=("Segoe UI", 12, "bold"), wraplength=690)
            if item.policy.priority <= 1:
                self.urgency_label.configure(foreground=ERROR)
            self.urgency_label.pack(fill="x", pady=(0, 8))
            marker_label = ttk.Label(header, text="TEST / EXERCISE", font=("Segoe UI", 12, "bold"))
            # Server-rendered weather and announcement designs include the message.
            # Keep explicit drill identification visible; other metadata is in Details.
            if explicit_test_mode(item.alert) is True:
                marker_label.pack(fill="x", pady=(0, 8))
            content = ttk.Frame(frame)
            content.pack(fill="both", expand=True)
            # Keep the viewport's allocation stable while asynchronous content
            # changes. Clam can otherwise leave the replacement canvas unmapped.
            content.grid_propagate(False)
            content.columnconfigure(0, weight=1)
            content.rowconfigure(0, weight=1)
            self.instructions = ScrolledText(content, wrap="word", height=1, width=1,
                                            font=("Segoe UI", 13), takefocus=True)
            configure_text(self.instructions)
            self.instructions.grid(row=0, column=0, sticky="nsew")
            body = "\n\n".join(dict.fromkeys(part for part in (
                text(field(item.alert, "body")), text(field(item.alert, "description")),
                text(field(item.alert, "instructions"))) if part))
            # Long titles and county lists belong in the scrollable viewport.
            # They must not use up the space reserved for written instructions.
            self.instructions.configure(padx=10, pady=8)
            self.instructions.tag_configure("heading", font=("Segoe UI", 17, "bold"), spacing3=6)
            self.instructions.tag_configure("area", font=("Segoe UI", 11), spacing3=8)
            self.instructions.insert("end", (text(field(item.alert, "title")) or "Notification") + "\n", "heading")
            if field(item.alert, "area"):
                self.instructions.insert("end", text(field(item.alert, "area")) + "\n", "area")
            self.instructions.insert("end", body or "No written instructions were supplied with this notification.")
            self.instructions.configure(state="disabled")
            background = text(field(item.alert, "background_color"))
            if (len(background) != 7 or not background.startswith("#")
                    or any(char not in "0123456789abcdefABCDEF" for char in background[1:])):
                background = SURFACE
            if self.visual_notification:
                configure_text(self.instructions, background=background,
                               foreground=contrasting_text_color(background))
            self.image_canvas = tk.Canvas(content, width=1, height=160, highlightthickness=0,
                                          background=background)
            self.image_canvas.bind("<Configure>", lambda _event: self._render_image())
            if not self.visual_notification:
                content.bind("<Configure>", lambda event: self.image_canvas.configure(
                    height=min(160, max(1, event.height // 3))))
            self.window.protocol("WM_DELETE_WINDOW", self.close_requested)
            self.window.bind("<Escape>", lambda _event: self.close_requested())
            self.window.bind("<Control-d>", lambda _event: self.show_details())
            wrapped_labels.append(self.urgency_label)

            def resize(event: Any) -> None:
                if event.widget is self.window:
                    wrap = max(200, event.width - 56)
                    for label in wrapped_labels:
                        label.configure(wraplength=wrap)
            self.window.bind("<Configure>", resize)
            fit_window(self.window, (760, 640), minimum=(420, 320))
            # Staying above other apps is independent of expiry/read policy.
            self.window.attributes("-topmost", True)
            self.window.deiconify()
            self.window.lift()
            self.window.update_idletasks()
            if item.policy.persistent:
                self.instructions.focus_set()
            if presenter.image_loader and field(item.alert, "image_url"):
                if presenter._image_slots.acquire(blocking=False):
                    self.status_var.set("Loading notification design...")
                    threading.Thread(target=self._load_image, name="alert-image", daemon=True).start()
                else:
                    self.status_var.set("Image unavailable. Showing the notification text.")
        except Exception:
            self.window.destroy()
            raise

    def close_requested(self) -> None:
        if self.item.policy.persistent:
            self.status_var.set(f"This notification stays visible until you select '{self.read_label}' or it expires.")
            self.ack.focus_set()
        else:
            self.presenter._respond(self.item.record_id, "dismissed")

    def _load_image(self) -> None:
        try:
            from PIL import Image, ImageOps
            data = self.presenter.image_loader(self.item.alert)
            if not data or len(data) > MAX_IMAGE_BYTES:
                raise ValueError("Image missing or too large")
            with Image.open(io.BytesIO(data), formats=NOTIFICATION_IMAGE_FORMATS) as source:
                if source.width < 1 or source.height < 1 or source.width * source.height > MAX_IMAGE_PIXELS:
                    raise ValueError("Image dimensions exceed the display limit")
                source.load()
                resized = ImageOps.exif_transpose(source)
                resized.thumbnail((1920, 1080))
                result = resized.convert("RGB")
            self._image_queue.put_nowait(result)
        except Exception:
            LOG.info("Optional alert image could not load", exc_info=True)
            self._image_queue.put_nowait(None)
        finally:
            self.presenter._image_slots.release()

    def _render_image(self) -> None:
        try:
            self._draw_image()
        except Exception:
            LOG.exception("Unable to render alert image")
            self._image_source = None
            self._image_ref = None
            self._rendered_size = None
            if not self.closed:
                self.instructions.grid()
                self.image_canvas.grid_remove()
                self.status_var.set("Image unavailable. Written instructions are shown above.")

    def _draw_image(self) -> None:
        if self.closed or self._image_source is None:
            return
        from PIL import Image, ImageOps, ImageTk
        size = (max(1, self.image_canvas.winfo_width()), max(1, self.image_canvas.winfo_height()))
        if min(size) <= 1:
            return
        if size != self._rendered_size:
            result = ImageOps.contain(self._image_source, size, Image.Resampling.LANCZOS)
            self._image_ref = ImageTk.PhotoImage(result, master=self.window)
            self.image_canvas.delete("announcement")
            self.image_canvas.create_image(size[0]//2, size[1]//2, image=self._image_ref,
                                           anchor="center", tags="announcement")
            self._rendered_size = size
        if self.image_canvas.winfo_ismapped():
            if self.visual_notification:
                self.instructions.grid_remove()
            self.status_var.set("")

    def poll_image(self) -> None:
        if self.closed:
            return
        try:
            result = self._image_queue.get_nowait()
        except queue.Empty:
            if self._image_source is not None:
                self._render_image()
            return
        if result is None:
            self.status_var.set("Image unavailable. Showing the notification text.")
            return
        try:
            self._image_source = result
            if not self.visual_notification:
                self.image_canvas.configure(height=min(160, max(1, self.image_canvas.master.winfo_height() // 3)))
            self.image_canvas.grid(row=0 if self.visual_notification else 1, column=0, sticky="nsew")
            self.window.update_idletasks()
            self._render_image()
        except Exception:
            LOG.exception("Unable to render alert image")
            self._image_source = None
            self.instructions.grid()
            self.image_canvas.grid_remove()
            self.status_var.set("Image unavailable. Written instructions are shown above.")

    def show_details(self) -> None:
        import tkinter as tk
        from tkinter.scrolledtext import ScrolledText
        window = tk.Toplevel(self.window)
        window.title("Notification details")
        window.transient(self.window)
        configure_theme(window)
        fit_window(window, (650, 450))
        details = ScrolledText(window, wrap="word", font="TkTextFont")
        configure_text(details)
        details.pack(fill="both", expand=True, padx=12, pady=12)
        lines = [test_marker(self.item.alert), "", "Received by desktop app.",
                 "Automatic receipt does not confirm human reading or safety."]
        for name in ("title", "sender", "event", "severity", "incident_kind", "incident_sequence", "incident_locale",
                     "priority", "area", "timestamp", "effective", "expires",
                     "display_timeout_seconds", "display_expires_at", "incident_id", "revision",
                     "source_name", "source_endpoint", "message_type", "body", "description", "instructions"):
            value = field(self.item.alert, name)
            if value and not (name == "description" and value == field(self.item.alert, "body")):
                lines.extend(("", f"{name.replace('_', ' ').capitalize()}: {value}"))
        details.insert("1.0", "\n".join(lines))
        details.configure(state="disabled")

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.window.destroy()
