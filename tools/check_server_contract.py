"""Compare a trusted SLL server checkout with the desktop app, without a PBX.

Run with the build interpreter, a reviewed server source tree and PHP CLI.
Only pure publication functions are selected from the Linux sender. The PHP
fixture follows the server's own test_desktop_api_delivery.py boundary before
route dispatch. No production config, transport, ledger or recipients are used.
"""
import argparse
import ast
from datetime import datetime, timedelta, timezone
import html
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
import sll_mass_notify as app
from sll_incidents import validate_projection
from sll_presentation import presentation_policy
from tests.test_sll_client_reliability import IsolatedClientTest, authenticated, sse


def producers(path):
    functions = {"announcement_api_record", "normalize_incident_context", "clean_payload_text",
                 "normalize_hex_color", "contrasting_text_color", "normalize_announcement_timeout_seconds",
                 "image_url_from_xml", "alert_api_record", "alert_beep", "alert_title", "alert_priority",
                 "compact_identifier", "alert_chain_key"}
    constants = {"ALERT_COLORS", "ALERT_MAP", "DEFAULT_ALERT", "CRITICAL_EVENTS", "URGENT_EVENTS"}
    members = []
    environment = dict(re=re, os=os, html=html, datetime=datetime, timezone=timezone, timedelta=timedelta)
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name in functions:
            members.append(node)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in constants:
            environment[node.targets[0].id] = ast.literal_eval(node.value)
    exec(compile(ast.Module(body=members, type_ignores=[]), str(path), "exec"), environment)
    assert functions | constants <= environment.keys()
    return environment


PHP_FIXTURE = r"""
$in=json_decode(stream_get_contents(STDIN),true,512,JSON_THROW_ON_ERROR);
require_once $in['module'].'/DesktopFleet.php';
require_once $in['module'].'/IncidentService.php';
foreach($in['headers'] as $name=>$value){$_SERVER['HTTP_'.strtoupper(str_replace('-','_',$name))]=$value;}
$client=['username'=>'desktop-1','client_id'=>'desktop-1','enabled'=>true];
$seen=['client_id'=>'desktop-1','seen_at'=>gmdate('c'),'client_report'=>desktop_client_report()];
$ready=\SLS\MassNotify\DesktopFleet::readiness($client,$seen,'');
$settings=['public_pbx_host'=>'pbx.example.test','sipnotify'=>['base_url'=>'https://pbx.example.test:8443/api/sipnotify'],
           'media_access'=>['desktop_authentication'=>true]];
$events=$in['events'];
$baseline=desktop_poll_events_after_cursor([], 'desktop-1','',100,null,'desktop-1');
$cursor=$baseline['last_event_id'];
$pages=[$baseline];
do {
    $batch=desktop_poll_events_after_cursor($events,'desktop-1',$cursor,100,null,'desktop-1');
    $public=array_map(fn($e)=>desktop_event_public_payload($e,$settings,$client),$batch['events']);
    $page=desktop_bound_poll_page($public,$batch,true);
    $pages[]=$page;
    $cursor=$page['last_event_id'];
    if(count($pages)>10){throw new RuntimeException('Pagination stalled');}
} while ($page['has_more']);
$stream=desktop_stream_events_after_cursor($events,'desktop-1','@sls:empty',null,'desktop-1');
$wire=[];
foreach($stream['events'] as [$id,$event]){$wire[]=[$id,desktop_event_public_payload($event,$settings,$client)];}
$service=new ReflectionClass(\SLS\MassNotify\IncidentService::class);
$projection=$service->getMethod('desktop')->invoke($service->newInstanceWithoutConstructor(),$in['record'],'desktop-1');
$projection['ok']=$projection['success'];
echo json_encode(compact('ready','pages','wire','projection'),JSON_THROW_ON_ERROR);
"""


def compare(module, php):
    producer = producers(module / "bin/sls_mass_notify/sls_notify.py")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    identifier = "inc_" + "b"*32
    events = []
    operations = []
    with mock.patch.dict(os.environ, SLS_ANNOUNCEMENT_SENDER="Fixture team"):
        for number in range(250):
            incident = None
            if number < 4:
                kind = ("initial", "update", "escalation", "all_clear")[number]
                incident = dict(incident_id=identifier, schema=1, severity="critical", kind=kind,
                                sequence=number+1, is_test=True, language_variant="es-mx", language_batch=1,
                                language_batches=2, operation_request_id=f"{number:032x}",
                                expires_at=(now + timedelta(minutes=3)).isoformat())
                operations.append(dict(sequence=number+1, kind=kind, message="Base", state="queued",
                                       claimed_at=now.isoformat(), language_jobs=[dict(
                                           delivery={"desktop_clients": ["desktop-1"]}, message="Aviso local",
                                           locale="es-mx", state="queued", job_id="job_" + "c"*32)]))
            image = "https://pbx.example.test/sls_mass_notify/announcement_20261201123000_abcdef_desktop.png"
            event = producer["announcement_api_record"](f"event-{number}", "Aviso local", "", [],
                    title="Aviso", image=number == 0, desktop_image_url=image if number == 0 else "",
                    is_test=number < 4, incident=incident)
            events.append(event)
    events.append(producer["alert_api_record"]({"id": "weather", "properties": {
        "event": "Tornado Warning", "severity": "Extreme", "areaDesc": "Fixture County",
        "description": "Weather fixture", "expires": (now + timedelta(hours=1)).isoformat()}}, "", []))
    for event in events:
        event.update(created_at=now.isoformat(), desktop_recipients=["desktop-1", "other"],
                     desktop_client_ids={"desktop-1": "desktop-1", "other": "other"})
    events.append(dict(events[-1], id="other", desktop_client_ids={"other": "other"}))
    record = dict(id=identifier, state="closed", title="Aviso", severity="critical", is_test=True,
                  template={"roster": [dict(id="one", desktop_username="desktop-1")],
                            "delivery": {"desktop_clients": ["desktop-1"]}},
                  created_at=now.isoformat(), responses={}, operations=operations)
    api = module / "api/sipnotify/index.php"
    source, boundary, dispatch = api.read_text(encoding="utf-8").partition("\n\n$endpoint = endpoint_slug();")
    assert boundary and all("'" + name + "'" in dispatch for name in (
        "desktop", "desktop/ack", "desktop/stream", "desktop/media", "desktop/incident", "desktop/incident/respond"))
    source = source.replace("__DIR__", json.dumps(api.parent.as_posix()))
    with tempfile.TemporaryDirectory() as work:
        harness = Path(work) / "desktop.php"
        harness.write_text(source + PHP_FIXTURE, encoding="utf-8")
        result = subprocess.run([php, str(harness)], input=json.dumps(dict(module=module.as_posix(),
            headers=app.desktop_client_headers(), record=record, events=events)), text=True, encoding="utf-8",
            stdout=subprocess.PIPE, timeout=30)
        if result.returncode:
            raise RuntimeError(result.stdout[:1000])
    data = json.loads(result.stdout)
    assert data["ready"]["client_version"] == app.APP_VERSION and data["ready"]["compatibility"] == "meets_minimum"
    projection = validate_projection(data["projection"], identifier, "desktop-1")
    assert len(projection["updates"]) == 3 and all("Aviso local" in line for line in projection["updates"])
    assert list(map(lambda page: len(page["events"]), data["pages"])) == [0, 100, 100, 51]
    for page in data["pages"]:
        page.update(ok=True, transport_capabilities={"preferred": "json_poll", "sse_available": False})
    messages = [event for page in data["pages"] for event in page["events"]]
    assert messages == [event for _, event in data["wire"]]
    assert all(event["desktop_recipients"] == ["desktop-1"] for event in messages)
    assert messages[0]["image_authentication"] == "desktop_basic"
    assert messages[0]["image_url"] == "https://pbx.example.test:8443/api/sipnotify/desktop/media?event_id=event-0"
    for transport in ("poll", "stream"):
        fixture = IsolatedClientTest()
        fixture.setUp()
        try:
            fixture.instance.config["endpoints"][0]["endpoint"] = "https://pbx.example.test:8443"
            worker = fixture.worker()
            if transport == "poll":
                with mock.patch.object(app, "fetch_endpoint", side_effect=[
                        (page, "", now.timestamp()) for page in data["pages"]]), \
                     mock.patch.object(worker.stop_event, "wait", side_effect=[False, True]):
                    worker.run()
            else:
                wire = authenticated("@sls:empty") + b"".join(sse("notification", event, key)
                                                            for key, event in data["wire"])
                assert worker._consume_stream(io.BytesIO(wire))[0]
            inbox = fixture.instance.inbox
            records = {row["event_id"]: row["payload"] for row in inbox.history(limit=500)}
            assert set(records) == {event["id"] for event in messages}
            assert inbox.statistics()["pending_receipts"] == 251
            assert records["event-0"]["image_url"] == messages[0]["image_url"]
            assert records["event-3"]["incident_kind"] == "all_clear"
            assert records["weather"]["area"] == "Fixture County"
            assert presentation_policy(records["event-0"]).priority == 0
            print(f"PASS {transport}: 251 exact receipts queued, 4 incident operations, weather, media and sender.")
        finally:
            fixture.doCleanups()
    print(f"PASS server readiness for {app.APP_VERSION}, participant updates, pagination and enrollment routing.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--php", default="php")
    args = parser.parse_args()
    compare(args.checkout.resolve(strict=True) / "slsmassnotifyserver", args.php)
