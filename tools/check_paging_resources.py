"""Bounded paging soak with synthetic audio. --silent-output also checks real waveOut zeros."""
import argparse
import base64
import ctypes
from ctypes import wintypes
import gc
import json
from pathlib import Path
import sys
import threading
import time
import tracemalloc
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
from sll_paging import LivePaging, WINDOW_BYTES
from sll_paging_probe import FakeStreamingOutput
from sll_playback import StreamingPlayback
from tests.test_sll_paging import snapshot, page, wait_for


def handles():
    count = wintypes.DWORD()
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    if not api.GetProcessHandleCount(api.GetCurrentProcess(), ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    return count.value


class Source:
    index = 0
    paging_namespace = "synthetic"
    paging_status = ""

    def __init__(self, block, count=1):
        self.stop_event = threading.Event()
        self.block = block
        self.count = count
        self.requests = []

    def paging_is_current(self):
        return not self.stop_event.is_set()

    def page_chunk(self, session, offset):
        self.requests.append(time.monotonic())
        end = offset + len(self.block)
        return dict(ok=True, page_id=session.page.page_id, offset=offset, next_offset=end,
                    discontinuity=False, ended=end >= self.count * len(self.block),
                    pcm_base64=base64.b64encode(self.block).decode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--silent-output", action="store_true")
    args = parser.parse_args()
    audio = SimpleNamespace(begin_page=lambda _: True, end_page=lambda: None)
    output = []
    def factory():
        output[:] = [FakeStreamingOutput()]
        return output[0]
    manager = LivePaging(audio, output=factory)
    owner = Source(bytes(range(256)) * (WINDOW_BYTES // 256))
    def exercise(key):
        manager.snapshot(owner, snapshot(page(f"{key:032x}")), continuous=True, server_time=time.time())
        wait_for(lambda: manager.active is None)
        assert output[0].played == owner.block and output[0].peak <= 16000
    exercise(0)
    gc.collect()
    before = handles()
    threads = threading.active_count()
    tracemalloc.start()
    started, cpu = time.monotonic(), time.process_time()
    for index in range(1, 101):
        exercise(index)
    manager.close()
    manager.thread.join(2)
    gc.collect()
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 12 * 1024**2 and retained < 2 * 1024**2
    assert len(owner.requests) == 101 and threading.active_count() == threads
    assert handles() <= before + 2
    print(json.dumps(dict(pages=100, samples=100 * WINDOW_BYTES // 2, seconds=time.monotonic()-started,
        cpu_seconds=time.process_time()-cpu, peak_python_bytes=peak, retained_python_bytes=retained,
        handle_delta=handles()-before, threads=threads, max_driver_bytes=output[0].peak)), flush=True)
    if not args.silent_output:
        return
    assert StreamingPlayback.available()
    # Run six seconds at actual 1 Hz cadence and cancel a second silent page.
    device = LivePaging(audio)
    for index, cancel in enumerate((False, True)):
        before = handles()
        owner = Source(bytes(32000), count=6)
        cpu, start = time.process_time(), time.monotonic()
        device.snapshot(owner, snapshot(page(f"{index:032x}")), continuous=True, server_time=time.time())
        if cancel:
            wait_for(lambda: device.active and device.active.playing)
            stop = time.monotonic()
            device.stop(device.active)
        device.thread.join(12)
        assert device.active is None and not device.output_retry, owner.paging_status
        elapsed = time.monotonic() - start
        if cancel:
            assert time.monotonic() - stop < 1
        else:
            assert len(owner.requests) == 6 and 5.9 <= elapsed < 10
        print(json.dumps(dict(native_silent_seconds=elapsed, cpu_seconds=time.process_time()-cpu,
            requests=len(owner.requests), stop_ms=round((time.monotonic()-stop)*1000, 1) if cancel else None,
            handle_delta=handles()-before)), flush=True)
    device.close()


if __name__ == "__main__":
    main()
