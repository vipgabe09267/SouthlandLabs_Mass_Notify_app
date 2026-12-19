"""Silent packaged checks with generated samples, no PBX or audio devices."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import threading
import time
from types import SimpleNamespace

from sll_paging import LivePaging, PAGE_PATH


class FakeStreamingOutput:
    """Collect synthetic samples only after the simulated device completes them."""
    MAX_QUEUED = 16000

    def __init__(self, *, hold=False):
        self.pending = bytearray()
        self.played = bytearray()
        self.hold = hold
        self.written = threading.Event()
        self.closed = threading.Event()
        self.opens = self.resets = self.peak = 0

    def open(self):
        self.opens += 1

    def write(self, pcm):
        assert len(pcm) % 2 == 0 and 0 < len(pcm) <= self.MAX_QUEUED - len(self.pending)
        self.pending.extend(pcm)
        self.peak = max(self.peak, len(self.pending))
        self.written.set()

    def queued(self):
        if not self.hold:
            self.played.extend(self.pending)
            self.pending.clear()
        return len(self.pending)

    def reset(self):
        self.pending.clear()
        self.resets += 1

    def close(self, *, reset):
        if reset:
            self.reset()
        assert not self.pending
        self.closed.set()


def check_paging(client):
    key = "0123456789abcdef" * 2
    device = FakeStreamingOutput(hold=True)
    audio = SimpleNamespace(begin_page=lambda _: True, end_page=lambda: None)
    profile = dict(live_paging_enabled=True, live_paging_chime=True)
    app = SimpleNamespace(config=dict(endpoints=[profile]), clear_fault=lambda _: None)
    def opening(index):
        return client.MassNotifyApp.live_page_chime(app, index)
    chime = opening(0)
    assert 3 * 32000 < len(chime) < 4 * 32000 and any(chime)
    pages = LivePaging(audio, output=lambda: device, interval=.05, opening_chime=opening)
    offsets = []
    samples = b"\x01\x00\xff\xff" * 1200

    def chunk(_session, offset):
        offsets.append(offset)
        data = samples[offset:offset + 2400]
        return dict(page_id=key, ok=True, offset=offset, next_offset=offset + len(data),
                    ended=offset + len(data) == len(samples), discontinuity=False,
                    pcm_base64=base64.b64encode(data).decode("ascii"))

    worker = SimpleNamespace(index=0, endpoint_cfg={"name": "Test PBX"}, paging_namespace="fixture",
                             stop_event=threading.Event(), paging_status="", page_chunk=chunk,
                             paging_is_current=lambda: True)
    # The same identity must key each snapshot, as for a transport worker.
    class Owner:
        pass
    owner = Owner()
    owner.__dict__.update(vars(worker))
    now = time.time()
    def stamp(delta):
        return datetime.fromtimestamp(now + delta, timezone.utc).isoformat()
    snapshot = dict(protocol=1, chunk_path=PAGE_PATH, sample_rate_hz=16000, channels=1,
                    encoding="pcm_s16le", poll_interval_ms=1000, window_seconds=8,
                    pages=[dict(page_id=key, title="Front Office", message="Live page in progress.",
                                started_at=stamp(-1), expires_at=stamp(12), ended=True)])
    root = client.Tk()
    root.withdraw()
    client.configure_theme(root)
    app.root, app.paging, app.paging_window = root, pages, None
    try:
        pages.snapshot(owner, snapshot, continuous=True, server_time=now)
        assert device.written.wait(3)
        pages.snapshot(owner, snapshot, continuous=True, server_time=now)
        indicator = app.paging_window = client.LivePageWindow(app, pages.active)
        root.update()
        assert indicator.stop_button.winfo_ismapped()
        assert "Front Office\nTest PBX\nLive page in progress." in indicator.text.get("1.0", "end")
        assert "Opening chime" in indicator.state.cget("text")
        device.hold = False
        assert device.closed.wait(3)
        assert offsets == [0, 2400] and device.opens == 1 and not device.resets
        assert device.played == chime + samples
        indicator.close()
    finally:
        pages.close()
        root.destroy()
