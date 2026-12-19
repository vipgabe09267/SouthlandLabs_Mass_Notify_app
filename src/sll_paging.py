"""Receive-only live paging. No inbox, persistence, microphone or SIP dependency."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import re
import threading
import time

from sll_playback import StreamingPlayback, PlaybackError
from sll_protocol import timestamp

PAGE_PATH = "/api/sipnotify/desktop/page"
MAX_RESPONSE = 512 * 1024
BYTES_PER_SECOND = 32000
WINDOW_BYTES = 8 * BYTES_PER_SECOND
FINAL_SECONDS = 12
PAGE_ID = re.compile(r"[0-9a-f]{32}")
MAX_OFFSET = 2**63 - 1


class PageUnavailable(Exception):
    """This page cannot be retrieved again."""


class PageDenied(Exception):
    """Revalidate the listener separately from notification delivery."""


class PageBackoff(Exception):
    def __init__(self, seconds):
        self.seconds = seconds


@dataclass(frozen=True)
class Page:
    page_id: str
    title: str
    message: str
    started: float
    deadline: float  # Monotonic time, derived once from the PBX clock.
    ended: bool
    started_monotonic: float


def parse_snapshot(value, *, server_time, now):
    expected = {"protocol": 1, "chunk_path": PAGE_PATH, "encoding": "pcm_s16le",
                "channels": 1, "sample_rate_hz": 16000, "window_seconds": 8, "poll_interval_ms": 1000}
    if not isinstance(value, dict) or any(type(value.get(k)) is not type(v) or value[k] != v
                                          for k, v in expected.items()):
        raise ValueError("Unsupported live paging format.")
    rows = value.get("pages")
    if not isinstance(rows, list) or len(rows) > 64:
        raise ValueError("Invalid live paging list.")
    result = {}
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("Invalid page.")
        key = item.get("page_id")
        title, message = item.get("title"), item.get("message")
        if (not isinstance(key, str) or not PAGE_ID.fullmatch(key) or key in result
                or type(item.get("ended")) is not bool
                or not isinstance(title, str) or len(title) > 1024
                or not isinstance(message, str) or len(message) > 8192):
            raise ValueError("Invalid page metadata.")
        started, expires = timestamp(item.get("started_at")), timestamp(item.get("expires_at"))
        if started is None or expires is None or expires <= started:
            raise ValueError("Invalid page lifetime.")
        if expires <= server_time or started > server_time + 5:
            continue
        # This text only goes to the transient page indicator.
        title = " ".join(title.split())
        message = " ".join(message.split())
        if not all(c.isprintable() for c in title + message):
            raise ValueError("Invalid page text.")
        result[key] = Page(key, title or "Live page", message, started,
                           now + (expires - server_time), item["ended"], now + (started - server_time))
    return result


def validate_request(page_id, offset):
    if (not isinstance(page_id, str) or not PAGE_ID.fullmatch(page_id)
            or type(offset) is not int or not 0 <= offset <= MAX_OFFSET or offset % 2):
        raise ValueError("Invalid live page request.")


def parse_chunk(value, page_id, requested):
    validate_request(page_id, requested)
    if (not isinstance(value, dict) or value.get("ok") is not True or value.get("page_id") != page_id
            or type(value.get("discontinuity")) is not bool or type(value.get("ended")) is not bool):
        raise ValueError("Invalid page response.")
    offset, following, encoded = value.get("offset"), value.get("next_offset"), value.get("pcm_base64")
    validate_request(page_id, offset)
    validate_request(page_id, following)
    if (offset < requested or (offset != requested and not value["discontinuity"])
            or not 0 <= following - offset <= WINDOW_BYTES or not isinstance(encoded, str)
            or len(encoded) != 4 * ((following - offset + 2) // 3)):
        raise ValueError("Inconsistent live page offsets.")
    data = base64.b64decode(encoded, validate=True)
    if len(data) != following - offset or base64.b64encode(data).decode("ascii") != encoded:
        raise ValueError("Invalid page audio length or encoding.")
    return data, following, value["discontinuity"], value["ended"]


@dataclass
class Progress:
    expires: float
    offset: int = 0
    suppressed: bool = False


@dataclass
class Session:
    owner: object
    page: Page
    progress: Progress
    cancelled: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    buffer: bytearray = field(default_factory=bytearray, repr=False)
    chime: bytearray = field(default_factory=bytearray, repr=False)
    discontinuity: bool = False
    final: bool = False
    playing: bool = False
    error: str = ""
    _abort: object = None

    def __post_init__(self):
        self.deadline = self.page.deadline
        if self.page.ended:
            self.drain()

    def drain(self):
        self.deadline = min(self.deadline, time.monotonic() + FINAL_SECONDS)

    def attach(self, abort):
        """Allow cancellation while a request waits for headers or sample bytes."""
        with self.lock:
            self._abort = abort
            stopped = self.cancelled.is_set()
        if stopped and abort:
            abort()

    def cancel(self):
        self.cancelled.set()
        with self.lock:
            abort = self._abort
            self.buffer.clear()
            self.chime.clear()
        if abort:
            abort()

    def current(self):
        return (not self.cancelled.is_set() and time.monotonic() < self.deadline
                and self.owner.paging_is_current())


class LivePaging:
    """One output across all profiles. Keep the current caller until the page ends."""

    def __init__(self, notifications, *, output=StreamingPlayback, interval=1.0, opening_chime=None):
        self.notifications = notifications
        self.output = output
        self.interval = interval
        self.opening_chime = opening_chime
        self.lock = threading.RLock()
        self.fetch_gate = threading.Lock()
        self.offers = {}
        self.progress = {}  # (account namespace, page ID) -> offsets and stop markers only
        self.active = None
        self.closed = False
        self.output_retry = 0.0
        self.thread = None

    def snapshot(self, owner, value, *, continuous, server_time):
        now = time.monotonic()
        try:
            pages = parse_snapshot(value, server_time=server_time, now=now)
        except (TypeError, ValueError, OverflowError):
            self.disconnect(owner)
            owner.paging_status = "Unsupported or invalid live paging data."
            return
        with self.lock:
            if self.closed or owner.stop_event.is_set():
                return
            self._prune(now)
            offers = {}
            for page in pages.values():
                key = owner.paging_namespace, page.page_id
                if key not in self.progress:
                    if len(self.progress) >= 2048:
                        owner.paging_status = "Waiting for earlier page records to expire."
                        continue
                    self.progress[key] = Progress(page.deadline)
                progress = self.progress[key]
                progress.expires = max(progress.expires, page.deadline)
                if page.ended and not continuous:
                    progress.suppressed = True
                if not progress.suppressed:
                    offers[page.page_id] = (page, progress)
            self.offers[owner] = offers
            current = self.active
            if current and current.owner is owner:
                page = pages.get(current.page.page_id)
                if not current.final and (current.progress.suppressed or not page):
                    current.cancel()
                elif page:
                    current.deadline = min(page.deadline, current.deadline)
                    if page.ended:
                        current.drain()
            if not owner.paging_status or owner.paging_status.startswith(("Waiting", "Unsupported")):
                owner.paging_status = "Ready for live pages."
            if current:
                for page, progress in offers.values():
                    if page.ended and progress is not current.progress:
                        progress.suppressed = True
            self._start_next()

    def _prune(self, now):
        for key, progress in list(self.progress.items()):
            if progress.expires <= now:
                del self.progress[key]

    def disconnect(self, owner):
        with self.lock:
            self.offers.pop(owner, None)
            if self.active and self.active.owner is owner:
                self.active.cancel()

    def stop(self, session):
        with self.lock:
            if session is self.active and session is not None:
                session.progress.suppressed = True
                session.cancel()

    def close(self):
        with self.lock:
            self.closed = True
            self.offers.clear()
            if self.active:
                self.active.cancel()

    def _start_next(self):
        if self.active or self.closed or time.monotonic() < self.output_retry:
            return
        now = time.monotonic()
        choices = [(page.started, owner.index, page.page_id, owner, page, progress)
                   for owner, offers in self.offers.items() for page, progress in offers.values()
                   if not progress.suppressed and page.deadline > now and not owner.stop_event.is_set()]
        if not choices:
            return
        # An arriving caller never interrupts another. Oldest waiting page wins,
        # then profile slot and page ID. Never replay a missed conversation.
        *_, owner, page, progress = min(choices, key=lambda row: row[:3])
        session = self.active = Session(owner, page, progress)
        self.thread = threading.Thread(target=self._run, args=(session,), name="PageOutput", daemon=True)
        try:
            self.thread.start()
        except RuntimeError:
            self.active = None
            self.thread = None
            raise

    def _opening(self, session, first_chunk):
        """Never delay a late join or use up the caller's remaining playback time."""
        if not self.opening_chime or time.monotonic() - session.page.started_monotonic > 4:
            return b""
        try:
            pcm = self.opening_chime(session.owner.index)
            budget = min(WINDOW_BYTES, (session.deadline - time.monotonic() - .5) * BYTES_PER_SECOND)
            if (isinstance(pcm, bytes) and len(pcm) <= 4 * BYTES_PER_SECOND
                    and not len(pcm) % 2 and len(pcm) + len(first_chunk) <= budget):
                return pcm
        except Exception:
            pass  # An unavailable optional chime cannot suppress the caller.
        return b""

    def _receive(self, session):
        failures = 0
        overlap = 0
        at_start = session.progress.offset == 0
        while session.current():
            with session.lock:
                backlog = len(session.buffer)
            if backlog > BYTES_PER_SECOND:
                session.cancelled.wait(.05)
                continue
            started = time.monotonic()
            offset = session.progress.offset
            try:
                # Even a retiring socket cannot overlap its replacement.
                if not self.fetch_gate.acquire(timeout=.1):
                    continue
                try:
                    if not session.current():
                        return
                    response = session.owner.page_chunk(session, offset)
                finally:
                    self.fetch_gate.release()
                if not session.current():
                    return
                data, following, reset, final = parse_chunk(response, session.page.page_id, offset)
                opening = b""
                if reset:
                    overlap = 0
                    at_start = False
                elif at_start and data:
                    at_start = False
                    opening = self._opening(session, data)
                    overlap = len(opening)
                if overlap and data:
                    # Use the PBX's leading digital silence for the chime. Never
                    # remove a nonzero sample, a partial sample or a later pause.
                    silence = (len(data) - len(data.lstrip(b"\0"))) & ~1
                    covered = min(overlap, silence)
                    data = data[covered:]
                    overlap = 0 if data else overlap - covered
                with session.lock:
                    if session.cancelled.is_set():
                        return
                    if reset:
                        session.buffer.clear()
                        session.chime.clear()
                        session.discontinuity = True
                    session.chime.extend(opening)
                    session.buffer.extend(data)
                    # Only the PBX can advance the network offset.
                    session.progress.offset = following
                    session.error = ""
                    if final:
                        session.drain()
                        session.final = True
                        session.progress.suppressed = True
                        return
                failures = 0
                delay = max(.05, self.interval - (time.monotonic() - started))
            except PageBackoff as exc:
                delay = max(.1, exc.seconds)
                session.error = "PBX busy. Waiting to retry the page."
            except PageDenied:
                if session.current():
                    session.owner.paging_denied()
                    session.cancel()
                return
            except (ValueError, TypeError, RecursionError, PageUnavailable):
                if session.current():
                    session.owner.paging_status = "Page unavailable or invalid. Waiting for the next page."
                    session.progress.suppressed = True
                    session.cancel()
                return
            except Exception:
                failures += 1
                delay = min(5, failures)
                session.error = "Page connection interrupted. Retrying."
            session.cancelled.wait(delay)

    def _run(self, session):
        device = None
        finished = False
        try:
            if not self.notifications.begin_page(session.cancelled) or not session.current():
                return
            device = self.output()
            device.open()
            session.owner.paging_status = "Ready for live pages."
            reader = threading.Thread(target=self._receive, args=(session,), name="PageReceiver", daemon=True)
            reader.start()
            start_at = None
            last_progress = time.monotonic()
            previous = 0
            while session.current():
                with session.lock:
                    reset, session.discontinuity = session.discontinuity, False
                if reset:
                    device.reset()
                    start_at = None
                    session.playing = False
                queued = device.queued()
                now = time.monotonic()
                if not queued or queued < previous:
                    last_progress = now
                if queued and now - last_progress > 3:
                    raise PlaybackError("Audio output stalled.")
                previous = queued
                with session.lock:
                    if session.discontinuity:
                        continue
                    if session.chime:
                        start_at = now  # The opening already gives us a jitter buffer.
                    elif session.buffer and start_at is None:
                        start_at = now + .18  # Small jitter allowance for the next poll.
                    source = session.chime or session.buffer
                    if session.final and not source and not queued:
                        finished = True
                        break
                    ready = session.final or (start_at is not None and now >= start_at)
                    size = min(3200, len(source), device.MAX_QUEUED - queued) if ready else 0
                    if size:
                        pcm = bytes(source[:size])
                        del source[:size]
                if size:
                    if not session.cancelled.is_set():
                        device.write(pcm)
                        session.playing = True
                    continue
                session.cancelled.wait(.015)
        except Exception:
            self._device_failed(session)
        finally:
            session.cancel()
            try:
                if device:
                    device.close(reset=not finished)
            except Exception:
                self._device_failed(session)
            self.notifications.end_page()
            with self.lock:
                if not finished and not session.progress.suppressed:
                    # A replacement snapshot may already contain the next caller.
                    offers = self.offers.get(session.owner, {})
                    if offers.get(session.page.page_id, (None, None))[1] is session.progress:
                        offers.pop(session.page.page_id)
                self.active = None
                self._start_next()

    def _device_failed(self, session):
        self.output_retry = time.monotonic() + 15
        session.owner.paging_status = "Windows audio output unavailable. Check the playback device."
        with self.lock:
            self.offers.clear()
