"""Exercise real packaged files and isolated per-user state without installing on the host.

Pass a trusted previous build workspace containing src and build/installer-payload.
Machine registration, process control and administrator ACLs are simulated.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import sll_install_safety as safety
import sll_installer as setup
import sll_mass_notify as client
from sll_store import Inbox
from sll_voices import VoiceStore


def package(root):
    return root / "build" / "installer-payload" / "SLL_Mass_Notify_Installer"


@contextmanager
def environment(target, root, version):
    pkg = package(root)
    assert pkg.is_dir() and (pkg / "_internal" / setup.APP_SHORT_NAME / setup.EXE_NAME).is_file()
    assert target.resolve().is_relative_to((ROOT / "build").resolve())
    links = {name: target.parent / (name + ".lnk") for name in ("application", "startup", "uninstall")}

    def validate(path, **_):
        if path.resolve() != target:
            raise ValueError("Test setup cannot leave its temporary folder")
        return target

    with ExitStack() as stack:
        def replace(name, **kwargs):
            return stack.enter_context(mock.patch.object(setup, name, **kwargs))
        for name in ("require_admin", "verify_protected_directory", "protect_new_directory",
                     "create_protected_directories", "write_uninstall_registry", "restore_uninstall_registry",
                     "remove_uninstall_registry", "stop_running_app"):
            replace(name)
        replace("delete_after_reboot", side_effect=AssertionError("Unexpected locked fixture file"))
        replace("registered_install_dir", return_value=target)
        replace("validate_install_dir", side_effect=validate)
        replace("snapshot_uninstall_registry", return_value=None)
        replace("machine_shortcuts", return_value=links)
        stack.enter_context(mock.patch.object(setup, "APP_VERSION", version))
        stack.enter_context(mock.patch.object(sys, "frozen", True, create=True))
        stack.enter_context(mock.patch.object(sys, "executable", str(pkg / "SLL_Mass_Notify_Installer.exe")))
        stack.enter_context(mock.patch.object(sys, "_MEIPASS", str(pkg / "_internal"), create=True))
        yield links


def install(target):
    setup.install_app(target, startup=None, auto_update=None, launch=False, remove_legacy=False)


def verify(target, version, root):
    manifest = safety.read_manifest(target)
    assert manifest["version"] == version
    assert not (target / safety.TRANSACTION_NAME).exists()
    assert safety.digest(target / setup.EXE_NAME) == safety.digest(root / "dist" / setup.APP_SHORT_NAME / setup.EXE_NAME)
    for name, expected in manifest["files"].items():
        assert safety.digest(target / name) == expected, name
    return len(manifest["files"])


def seed_user(user, previous):
    # Generate a real baseline-format inbox and synthetic user-scoped DPAPI values.
    script = """
import sys, json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import sll_mass_notify as old
from sll_store import Inbox
assert old.APP_VERSION == '1.0.16'
root=Path(sys.argv[2])
old.CONFIG_PATH=root/'settings.json'
old.CONFIG_DIR=root
p=old.normalize_endpoint(dict(endpoint='https://fixture.example.test',username='fixture',
    desktop_client_id='fixture-id',password=old._protect_with_dpapi('fixture password')),0)
p.pop('live_paging_enabled', None)
p2=dict(p,username='second',desktop_client_id='second-id',password='cred:'+old.profile_credential_target(1,'password')+'/fixture-only')
cfg=old.normalize_config(dict(endpoints=[p,p2],startup_enabled=False,auto_update_enabled=False,
    announcement_tts_voice='en_US-amy-low',audio_sound='local.wav'))
old.save_config(cfg)
db=Inbox(root/'notifications.sqlite3')
ns=old.profile_namespace(p)
db.receive(ns,'fixture-event',dict(kind='announcement',title='Synthetic history'),receipt_event_id='fixture-event')
request=db.begin_human_response(ns,'inc_'+'1'*32,'received',protected_note=old._protect_with_dpapi('fixture note'))
db.close()
print(request['request_id'])
"""
    request_id = subprocess.check_output([sys.executable, "-c", script, str(previous / "src"), str(user)],
                                         text=True, timeout=30).strip()
    (user / "audio").mkdir()
    shutil.copyfile(ROOT / "assets/audio/Facility.wav", user / "audio/local.wav")
    voice = user / "voices/en_US-amy-low"
    voice.mkdir(parents=True)
    for item in VoiceStore().entries("en_US-amy-low"):
        shutil.copyfile(ROOT / ".tools/tts" / item["name"], voice / item["name"])
    return request_id


def check_user(user, request_id):
    with mock.patch.object(client, "CONFIG_PATH", user / "settings.json"), \
            mock.patch.object(client, "CONFIG_DIR", user), \
            mock.patch.object(client, "_read_windows_credential", return_value="fixture reference"):
        config = client.load_config()
        assert all(not p["live_paging_enabled"] for p in config["endpoints"])
        assert not config["startup_enabled"] and not config["auto_update_enabled"]
        assert config["audio_sound"] == "local.wav" and config["announcement_tts_voice"] == "en_US-amy-low"
        assert client.unprotect_secret(config["endpoints"][0]["password"]) == "fixture password"
        assert config["endpoints"][1]["password"] == "cred:" + client.profile_credential_target(1, "password") + "/fixture-only"
        assert client.unprotect_secret(config["endpoints"][1]["password"]) == "fixture reference"
    assert VoiceStore(bundled=user / "empty", cache=user / "voices").location("en_US-amy-low", verify=True)
    ns = client.profile_namespace(config["endpoints"][0])
    db = Inbox(user / "notifications.sqlite3")
    try:
        assert db.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.history()[0]["event_id"] == "fixture-event"
        assert db.pending_receipts(ns)[0]["event_id"] == "fixture-event"
        retry = db.pending_human_response(ns, "inc_" + "1" * 32)
        assert retry["request_id"] == request_id and client._unprotect_with_dpapi(retry["protected_note"]) == "fixture note"
    finally:
        db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, required=True)
    previous = parser.parse_args().previous.resolve(strict=True)
    current = client.APP_VERSION
    with tempfile.TemporaryDirectory(dir=ROOT / "build", prefix="upgrade-") as directory:
        base = Path(directory).resolve()
        target, user = base / "installation", base / "user"
        user.mkdir()
        request_id = seed_user(user, previous)
        def files():
            return {p.relative_to(user): safety.digest(p) for p in user.rglob("*") if p.is_file()}
        initial = files()
        with environment(target, ROOT, current):
            install(target)
            print("Clean setup verified", verify(target, current, ROOT), "owned files", flush=True)
            assert not setup.uninstall_app(quiet=True)
        assert files() == initial
        with environment(target, previous, "1.0.16"):
            install(target)
            print("Baseline setup verified", verify(target, "1.0.16", previous), "owned files", flush=True)
        defaults = (target / setup.DEFAULTS_NAME).read_bytes()
        retained = target / "unrelated.txt"
        retained.write_text("keep me", encoding="utf8")
        with environment(target, ROOT, current) as links:
            # Simulate losing the process after the journal and integration changes,
            # before commit. Leave the journal exactly as a stopped process would.
            with mock.patch.object(setup.FileTransaction, "commit", side_effect=InterruptedError), \
                    mock.patch.object(setup.FileTransaction, "rollback"):
                try:
                    install(target)
                except InterruptedError:
                    pass
            assert (target / safety.TRANSACTION_NAME).is_file()
            assert safety.recover_interrupted_upgrade(target, secure_directory=setup.verify_protected_directory,
                                                      integration_recovery=setup.prepare_integration_recovery)
            print("Interrupted replacement recovered", verify(target, "1.0.16", previous), "owned files", flush=True)
            install(target)
            print("Upgrade verified", verify(target, current, ROOT), "owned files", flush=True)
            assert (target / setup.DEFAULTS_NAME).read_bytes() == defaults
            assert files() == initial
            assert not setup.uninstall_app(quiet=True)
            assert all(not path.exists() for path in links.values())
            assert retained.read_text(encoding="utf8") == "keep me"
            assert not (target / setup.EXE_NAME).exists()
        assert files() == initial
        check_user(user, request_id)
        print("PASS clean install, 1.0.16 recovery, upgrade, uninstall and user data retention", flush=True)


if __name__ == "__main__":
    main()
