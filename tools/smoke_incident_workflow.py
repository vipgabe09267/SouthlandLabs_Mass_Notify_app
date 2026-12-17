"""Native participant UI, DPAPI and SQLite with synthetic data and no PBX traffic."""
from pathlib import Path
import sys
import time
import tkinter as tk
from tkinter import ttk
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
import sll_mass_notify as app
from sll_incidents import IncidentClient, IncidentResponseWindow
from sll_presentation import AlertPresenter
from sll_store import Inbox


def widgets(parent):
    for widget in parent.winfo_children():
        yield widget
        yield from widgets(widget)


def wait_for(root, window):
    deadline = time.monotonic() + 5
    while window.busy and time.monotonic() < deadline:
        root.update()
        time.sleep(0.01)
    root.update()
    assert not window.busy


def check(root, dpi):
    identifier = "inc_" + "a"*32
    title = "Emergency drill at the testing facility"
    details = dict(ok=True, success=True, schema=1, id=identifier, title=title, state="open", is_test=True,
                   person={"desktop_username": "fixture"}, response=None,
                   updates=[dict(kind="update", sequence=2, message="Aviso local", state="queued")])
    posts = []
    def request(method, path, data):
        if method == "POST":
            posts.append(data)
            if len(posts) == 1:
                raise TimeoutError("Fixture reply interrupted")
            details.update(response={"response": data["response"], "note": data["note"]})
        return details.copy()

    inbox = Inbox(":memory:")
    selected = []
    presenter = AlertPresenter(root, lambda *_: None, lambda *_: None, lambda *_: None,
                               on_incident_response=selected.append, history_loader=inbox.history_page)
    try:
        record, _ = inbox.receive("one", "first", dict(title=title, body="Test message", test_only=True,
                                 response_incident_id=identifier, incident_kind="update", severity="critical"))
        for i in range(105):
            inbox.receive("one", f"event-{i}", {"title": f"Regular notice {i}"})
        client = IncidentClient(request, inbox, "one", "fixture", identifier, protect=app._protect_with_dpapi,
                                unprotect=app._unprotect_with_dpapi, expected_test=True)
        dialog = IncidentResponseWindow(root, client)
        dialog.window.geometry("500x420")
        wait_for(root, dialog)
        assert dialog.heading.cget("text").startswith("DRILL / TEST")
        assert "Aviso local" in dialog.updates.get("1.0", "end")
        for button in dialog.buttons.values():
            button.focus_force()
            root.update()
            canvas = dialog.scroll.canvas
            top = button.winfo_rooty() - canvas.winfo_rooty()
            assert -2 <= top and top + button.winfo_height() <= canvas.winfo_height()+2, (dpi, top)
            assert button.winfo_width() >= button.winfo_reqwidth()
        dialog.note.insert("1.0", "a"*501)
        dialog.buttons["safe"].invoke()
        assert not posts and "500" in dialog.status.get()
        dialog.note.delete("1.0", "end")
        note = "Prueba de ubicación\nSecond line"
        dialog.note.insert("1.0", note)
        dialog.buttons["needs_assistance"].invoke()
        wait_for(root, dialog)
        assert len(posts) == 1 and dialog.buttons["safe"].instate(("disabled",))
        assert dialog.note.cget("state") == "disabled"
        assert inbox.pending_human_response("one", identifier)["protected_note"].startswith("dpapi:")
        dialog.close()
        presenter.show_history()
        history = presenter._history_window
        history.geometry("620x500")
        root.update()
        controls = list(widgets(history))
        buttons = {w.cget("text"): w for w in controls if isinstance(w, ttk.Button)}
        rows = next(w for w in controls if isinstance(w, tk.Listbox))
        assert rows.size() == 100
        buttons["Next"].invoke()
        assert rows.size() == 6
        buttons["Previous"].invoke()
        entry = next(w for w in controls if isinstance(w, ttk.Entry))
        entry.insert(0, "testing facility")
        root.update()
        assert rows.size() == 1 and "TEST" in rows.get(0)
        entry.delete(0, "end")
        next(w for w in controls if isinstance(w, ttk.Checkbutton)).invoke()
        assert rows.size() == 1 and "Unconfirmed" in rows.get(0)
        buttons["Respond to incident"].invoke()
        assert selected == [record]
        dialog = IncidentResponseWindow(root, client)
        wait_for(root, dialog)
        assert dialog.note.get("1.0", "end-1c") == note
        assert len(posts) == 1
        dialog.buttons["needs_assistance"].invoke()
        wait_for(root, dialog)
        assert len(posts) == 2 and posts[0] == posts[1]
        assert client.pending() is None and "PBX confirmed" in dialog.status.get()
        assert not dialog.note.get("1.0", "end-1c")
        details["state"] = "closed"
        dialog.refresh.invoke()
        wait_for(root, dialog)
        assert all(button.instate(("disabled",)) for button in dialog.buttons.values())
        assert "closed" in dialog.status.get()
        buttons["Refresh"].invoke()
        assert rows.size() == 0
        dialog.close()
    finally:
        presenter.shutdown()
        inbox.close()


if __name__ == "__main__":
    for dpi in (96, 120, 144, 192):
        root = tk.Tk()
        root.withdraw()
        root.tk.call("tk", "scaling", dpi / 72)
        original = tk.Toplevel
        def invisible(*args, **kwargs):
            result = original(*args, **kwargs)
            result.attributes("-alpha", 0.0)
            return result
        errors = []
        root.report_callback_exception = lambda _kind, value, _trace: errors.append(value)
        try:
            with mock.patch.object(tk, "Toplevel", side_effect=invisible):
                check(root, dpi)
            assert not errors, errors
        finally:
            root.destroy()
        print(f"PASS {dpi} DPI: incident details, keyboard reachability, history, DPAPI, explicit retry, closure.")
