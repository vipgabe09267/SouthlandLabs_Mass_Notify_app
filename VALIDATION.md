# SLL Mass Notify for Windows 1.0.17-beta

Local validation on Windows 11 x64, December 17–18, 2026. The previous public build is [1.0.16](https://github.com/vipgabe09267/SouthlandLabs_Mass_Notify_app/releases/tag/v1.0.16). This build uses the supplied 0.2.5-beta desktop contract. Server candidate `6463cf7956314603a58ce616c0a071b8649efd8a` was unavailable in the public repository and local checkout. Its stated minimum desktop version is 1.0.16-beta.

## What was tested

| Area | Evidence |
| --- | --- |
| Regression suite | 535 tests passed in the clean build and independently. These include the existing delivery, image, weather, incident, recovery, voice, updater, startup, tray, History and installation tests. |
| Notification audio | All 32 combinations of four sender modes, mute, chime and speech. Checked exact speech, explicit drill markers, malformed directives, legacy beep behavior and durable receipts. |
| Listener discovery | Tested polling, unchanged feeds, authenticated SSE without a page cursor, planned renewal, fresh baselines, 30-second presence refresh and opt-out. |
| Local HTTPS | Three loopback runs with a temporary certificate. Default trust rejected the fixture. The isolated client then verified TLS with the fixture certificate and checked Basic authentication, profile headers, fragmented SSE, live audio, a simultaneous alert receipt and listener withdrawal. The old idle stream stopped within the one-second test deadline. |
| Live playback | Checked empty and partial chunks, large responses, missing samples, rolling-window jumps, delayed output, final bytes, short pages and duplicates. Repeated snapshots retained their offset. Manual stop, changing profiles or enrollment, sleep, revocation, mute and shutdown stopped output. |
| Optional opening chime | Tested saved per-PBX choices, default off, global chime and mute preferences, partial silence across chunks, immediate speech, gaps, late joins, missing assets and cancellation. Loopback HTTPS checks passed with the chime enabled and disabled. |
| Chime timing | The packaged opening tone had 51,852 mono samples at 16 kHz. The four notes matched the older PBX default within 1 Hz. A Windows test checked the exact sequence before replacing output with silence. With immediate speech or 3.24 seconds of leading silence, one device received 67,852 samples including the one-second synthetic caller. Stopping during the chime released the device in 229 ms. |
| Multiple PBXs | One caller at a time. Stop markers are isolated by origin, account, enrollment and page ID. A replacement snapshot can start the next caller without another discovery event. |
| Resource usage | 100 full-window synthetic pages delivered 12.8 million samples in order. Traced Python allocations peaked at about 1.3 MiB. Thread and handle counts did not increase across the fake-device run. This measures the paging fixture, not total application memory. |
| Windows audio | Sent six one-second blocks of silence through one native waveOut handle. The output test used about 0.02 CPU seconds over 7.18 seconds. Cancelling a second page closed the device in about 230 ms. Native handles stabilized after initialization across 15 open, play or cancel, and close cycles. |
| Prior server | The [0.2.4-beta checkout](https://github.com/vipgabe09267/SouthlandLabs_Mass_Notify_server/tree/94d7b51751aa597cb608e22907336639a7483e77) produced 251 synthetic events for each of polling and streaming. Each path queued 251 exact receipts, with no extra recipient or history replay. |
| Desktop UI | Private Windows desktop fixtures cover 100%, 125%, 150% and 200% scaling, normal and compact work areas, long page text, keyboard navigation, notification layout and setup. Work-area tests include simulated secondary monitors with negative coordinates. |
| Installation | Temporary targets exercise clean setup, upgrade from the actual 1.0.16 payload, interrupted replacement recovery and uninstall. Checks cover all owned files, retained unrelated files, optional voices, imported WAV, preferences, Windows credential references, DPAPI values, History, an unsent receipt and a protected incident retry. |
| Packaged app | All eight voices synthesized offline using an isolated cache. The packaged app displayed the live page indicator and delivered the expected PCM samples in order. In a local update test the beta channel selected 1.0.17-beta and the stable channel skipped it. |

The installer in the distribution ZIP matched the standalone executable byte for byte. The ZIP passed its SHA-256 check. The December 18 installer SHA-256 is `52ac1dced574250cd80234cccaaaacfd73b6c06f7cd7294e9db076f391d5c89a`.

On December 18 the elevated installer upgraded the earlier local 1.0.17-beta build in place. The executable matched the tested build, all 2,453 installed files and three shortcuts passed verification, and the application reopened in the user session. The saved settings and installation preferences were unchanged. The private desktop also passed the full package upgrade and chime playback checks. At 200% scaling on a compact monitor, the secondary actions moved to **More** and the listener and chime controls remained accessible by keyboard.

The local installer is unsigned. The fixture uses test credentials, temporary shortcut locations, simulated machine registry and administrator permissions, and an isolated user directory. It does not change an installed copy of the application. No live alert, emergency action, call or human response was sent.

## Remaining acceptance checks

- Use a dedicated test enrollment on the candidate PBX to check the 45-second presence display, group assignment, end-of-page timing and live proxy behavior.
- Check whether the PBX already includes an opening tone. Leave the extra chime off in that case. Timing against a physical phone has not been measured.
- Listen through the intended Windows speakers and test a physical output-device change, sleep and resume. Check actual multi-monitor placement.
- Run the elevated installer on a clean Windows machine before broader distribution. Verify the real machine registry, startup and removal paths.

## Repeat the additional checks

Use the [build instructions](README.md#build-and-validation) first. The TLS fixture needs OpenSSL CLI. The upgrade fixture needs a trusted 1.0.16 build workspace containing the source and expanded installer payload, plus the pinned Amy voice in the local build cache.

```powershell
$python = ".\.venv-build\Scripts\python.exe"
& $python tools/check_paging_https.py --openssl "C:\Program Files\Git\usr\bin\openssl.exe"
& $python tools/check_paging_https.py --openssl "C:\Program Files\Git\usr\bin\openssl.exe" --chime
& $python tools/check_paging_resources.py --silent-output
& $python tools/run_isolated_desktop_checks.py --application dist/SLL_Mass_Notify/SLL_Mass_Notify.exe --full-payload
& $python tools/check_windows_upgrade.py --previous C:\path\to\trusted-1.0.16-workspace
```

<details>
<summary>Previous validation for 1.0.16</summary>

## SLL Mass Notify for Windows 1.0.16

Windows validation completed December 16, 2026. The starting app was [1.0.15-beta on main](https://github.com/vipgabe09267/SouthlandLabs_Mass_Notify_app/commit/7fae17c4e0d4769f15d834d0270dd8846a1de9c3). The server comparison used [0.2.4-beta at 94d7b51](https://github.com/vipgabe09267/SouthlandLabs_Mass_Notify_server/tree/94d7b51751aa597cb608e22907336639a7483e77). No server code was changed.

## Windows 11 upgrade

The installer exited successfully. Settings and Windows Installed Apps both reported 1.0.16. Saved PBX connections authenticated. No live announcement or participant response was sent during validation.

| Check | Observed result |
| --- | --- |
| Installed files | All 2,453 owned files matched the installation manifest. The installed executable matched the packaged executable. |
| Existing data | History and receipt counts were unchanged. SQLite integrity checks passed before and after the upgrade. The retry table gained the note column. |
| Settings | Machine defaults were unchanged. Individual user preferences were not compared against a pre-install snapshot. |
| Windows integration | Application, Startup and Uninstall shortcuts targeted the expected programs and arguments. A second launch returned to the original Settings process. |
| Presentation | The installed executable passed the always-on-top, stacking, label, plain message, image and dismissal checks twice. |
| Audio | The first silent playback check exited with code 1 without a diagnostic. Three subsequent runs passed, including one concurrent with the UI tests. Each completed preview, announcement and weather playback using one warm Piper worker. The initial failure could not be reproduced. |
| Speech models | All eight voices synthesized successfully using the installed executable and a temporary cache for optional models. |

Installer SHA-256 is `667af67b8589334971f6b21ae159c487b8e0e5aadd8b9d961d29cd13de69d114`. Installed application SHA-256 is `a6aeb9020d96cf047c07a797d3c4034538390930b98f23f2de74d7d6582a1b6f`.

## Behavior changes

| Previously | What to expect in 1.0.16 |
| --- | --- |
| A critical incident could inherit the ordinary announcement priority. | Validated critical and warning incidents display as urgent. Initial alerts, updates, escalations and all-clears have distinct labels and receipts. |
| A participant saw the incident title and current response only. | The response window shows published updates for that participant, newest first. It excludes drafts, uncertain operations, other language groups and operator-only data. |
| The client omitted the server's optional note. | Add up to 500 characters. After an interrupted send, the original choice and note are locked for deliberate retry. The PBX must return the matching response and note. |
| Popup History used a small memory cache. The tray showed only recent saved entries. | Both open saved History. Search spans retained pages, including the PBX name, message, sender and area. Unconfirmed only finds saved retries. Each entry distinguishes local status from the PBX response. |
| Long titles and areas could leave little space for text. | The title and area scroll with the message. They remain visible in the written fallback if artwork fails. |
| A translated incident always used the selected voice. | An explicit incident locale selects a matching installed voice where available. No speech model is downloaded on receipt. |
| A failed poll could reconnect even with automatic reconnect turned off. | The affected profile waits for manual Reconnect. Other profiles continue independently. |
| The client understood unchanged replies but did not send the server's validator. | Only complete continuous polling pages can supply the next feed validator. Baselines, gaps and interruptions reset it. |
| An SSE notification over 64 KiB on one line could interrupt the stream. | The line limit now matches the 512 KiB event limit. Long weather text has a dedicated regression test. |

## Desktop routes

The [server dispatcher](https://github.com/vipgabe09267/SouthlandLabs_Mass_Notify_server/blob/94d7b51751aa597cb608e22907336639a7483e77/slsmassnotifyserver/api/sipnotify/index.php#L1411-L1428) declares six desktop routes under `/api/sipnotify/desktop`. All six have client implementations. The table describes what was exercised locally.

| Method and suffix | Behavior checked | Evidence |
| --- | --- | --- |
| GET base path | Live baseline, enrollment routing, opaque cursor, multi-page ordering, gap recovery, unchanged results, PHP-FPM preference, HTTP Date and smaller retry pages | Server PHP page functions and client polling tests |
| GET `/stream` | Protocol 2, authenticated handshake, heartbeat, renewal, capacity fallback, retry delays, cursor resets, revocation and long JSON notifications | Server PHP event selection, simulated SSE framing and desktop worker tests |
| POST `/ack` | Durable queue per event and enrollment, exact ID confirmation, temporary retry, terminal rejection, no implied human response | Client queue and simulated HTTP replies. Production receipt storage needs a live test. |
| GET `/media` | Forwarded HTTPS port, authorized event ID, opt-in credentials per profile, plain images without credentials, written fallback | Server URL generation, client request tests, native rendering. Enable **Labs: authenticated images** on the matching profile for this route. |
| GET `/incident` | Participant identity, incident and drill status, localized queued updates, current answer and closure | Server participant projection and desktop dialog |
| POST `/incident/respond` | Read, safe and assistance choices, optional note, same request after interruption, no automatic retry | Simulated requests, temporary SQLite, Windows DPAPI and native controls. A live roster assignment is needed for end-to-end confirmation. |

The server's [readiness policy](https://github.com/vipgabe09267/SouthlandLabs_Mass_Notify_server/blob/94d7b51751aa597cb608e22907336639a7483e77/docs/DESKTOP_READINESS.md) returned `meets_minimum` for version 1.0.16, payload schema 1 and SSE protocol 2 at its default minimum. An administrator can choose a higher minimum. Fleet reports, enrollment, panic activation, incident dispatch, operator roll call and reviewed resource links are separate server or operator functions. The receiver does not acquire those permissions.

### Cross-repository results

The local harness used the server's Python publication functions, PHP recipient selection, polling pages, stream selection, image URL generation, participant projection and readiness calculation. It ran the desktop transport worker against 250 announcements and one weather event. Each transport retained exactly 251 records and queued 251 individual receipts. The poll returned a baseline followed by 100, 100 and 51 records. A separate event assigned to another enrollment was excluded. The check included a Spanish language batch, four incident operations and an authenticated image on port 8443.

This harness runs without FreePBX. HTTP responses and stream framing are simulated. The server's Linux-only isolated fleet runner, public reverse proxy, deployed certificate, actual delivery ledger and a live roster were outside the local run. The server's five selected desktop qualification suites passed on Windows, covering 105 of the tests below.

## Feature checks

The starting build passed 478 automated tests. The revised build passed 493 across 30 modules, including 15 new server compatibility regressions. Counts below are disjoint. The native UI fixtures and packaged checks are additional.

| Area | Tests | What the checks cover |
| --- | ---: | --- |
| Client and settings | 87 | Profile save, disabled and empty profiles, address and credential changes, saved connection testing, legacy configuration, status updates, cached updates and image fallback |
| Transport | 96 | Polling, streams, policy negotiation, fallback, timeouts, live-only delivery, routing, receipts and media |
| Inbox and incidents | 44 | Durable SQLite state, deduplication, retention, expiry, priority, response authorization, optional notes, migration and retries |
| Speech and audio | 76 | WAV support and import, chime preference, voice download and cancellation, fallback, offline synthesis, output completion, expiry and interruption |
| Presentation | 51 | Priority order, explicit test markers, acknowledgement, timing, image layout, readable controls and monitor work areas |
| Tray, Windows events and local control | 30 | Tray callbacks, Explorer restart handling, single-instance control, sleep and wake signals, network grace and fault recovery |
| Updates and diagnostics | 25 | Version selection, approved release sources, file checks, cache cleanup, logging and diagnostic redaction |
| Packaging and maintenance | 84 | Runtime and dependency pins, inventories, installer ownership, rollback fixtures, legacy migration, shortcut handling and setup exit codes |

### Native Windows and package checks

- Settings, setup, History and participant controls were exercised on a private Windows desktop at 100%, 125%, 150% and 200% scaling. The incident test covered keyboard focus, note limits, a lost reply, reopening, manual retry and a closed incident.
- The notification fixture displayed a fresh publication and skipped old history. Separate checks covered always-on-top behavior, routine dismissal, urgent read controls, drill labels, resized images and written fallback.
- The app and installer used CPython 3.14.10 and OpenSSL 3.5.9. The build checked pinned wheel hashes and dependency consistency. The package checker compared bundled bytecode with source, inventories and the installer payload.
- Two temporary upgrade fixtures passed. One checked all 2,453 owned files, retained the unchanged bundled model and replaced one changed fixture file. The other installed the complete payload with real Windows shortcut creation, handled a stuck test process and its child, and retained unrelated files and a same-name process in another folder.
- All eight voice models produced 16-bit PCM using an isolated cache. The optional Amy download also passed its separate integrity and synthesis check. The speech probe used three full buffers and simulated delayed playback completion. Speaker quality and physical device changes still need listening tests.
- Defensive regression coverage includes Windows credential storage, HTTPS verification, media access rules, profile isolation, local control, update integrity and installation ownership. These are regression tests. They do not establish independent security certification.

## Manual deployment checks

1. Open Settings and check version 1.0.16. Confirm that the expected PBX profiles, startup choice and audio preferences remain selected.
2. Select **Test saved connection**. Check each enabled profile in **Health**. A polling connection is healthy when the server prefers it.
3. Use **Local preview**, **Play sound** and **Test voice**. Listen for the last word and try dismissal during playback.
4. On an authorized test PBX, target only a test desktop. Send a routine message, a colored alert and a clearly marked drill. Compare the event receipt on the server with History on the laptop.
5. With a test roster assignment, check the incident updates and submit a harmless drill response with a note. Verify it on the server separately from the receipt. Check the all-clear and closed state.
6. Sleep and resume the laptop. Confirm it skips missed messages and receives the next new test. Check the deployed proxy and network path if the live stream stalls.

The Windows package is unsigned. Before managed deployment, sign the package and check installation, recovery and removal on a clean machine.

## Repeating the checks

Use the [Windows build instructions](README.md#build-and-validation) first. With a trusted checkout at the server revision above and PHP CLI installed, run these from the app checkout.

```powershell
.\.venv-build\Scripts\python.exe -m unittest discover -v
.\.venv-build\Scripts\python.exe tools/check_server_contract.py C:\path\to\server --php C:\path\to\php.exe
.\.venv-build\Scripts\python.exe tools/run_isolated_desktop_checks.py --full-payload --application dist/SLL_Mass_Notify/SLL_Mass_Notify.exe
```

</details>
