# R0 StackChan feasibility

**R0 outcome.** The factory voice MCP experiment passed for English tool calls, and the owner selected the factory XiaoZhi + MCP route for the R1 pilot ([ADR 0001](adr/0001-pilot-voice-route.md)). Local stop, mute, reconnect and Indonesian replies on that route remain open checks. The direct VPS voice bench remains available for comparison.

## Bench log

| Check | Result | Evidence |
|---|---|---|
| USB enumeration | Passed | Windows reports `USB Serial Device (COM3)` started with `usbser.inf`, USB VID `303A` and PID `1001`. Rechecked after the owner confirmed the SKU. |
| Passive serial read | Passed for access | Opened `COM3` at 115200 with DTR and RTS disabled. A 22-second probe received 10,602 characters. A separate short sample contained firmware logging, with no reset or crash markers in that sample. Probes sent no commands and retained no raw logs. |
| Exact unit and current firmware | Owner-confirmed | Standard K151, firmware v1.6.2. |
| Touch activation | Passed, owner-observed | Owner reported successful touch activation on the current firmware. |
| Microphone | Passed, owner-observed | Owner reported that Microphone Test passed. |
| Speaker | Passed, owner-observed | Owner reported audible playback on the current firmware. |
| Servo | Passed, owner-observed | Owner reported that Servo Test passed. This establishes basic movement, with local limits and stop behavior still to be tested on the selected route. |
| Default wake word | Passed at a distance on the factory firmware, owner-observed | After an initial failure, the owner confirmed that “Hi, StackChan” activates the current firmware when spoken close to the device. On 2026-12-11 the owner reported that the original factory firmware (the selected pilot route, ADR 0001) wakes on the spoken wake word without speaking close to the device. Exact distance, false starts and repeatability are unmeasured. |
| Local interruption and reconnect | Pending | No stop result was reported. Test local mute and stop under network loss and reconnect on the selected Sanding route. |
| Factory recovery | Procedure located, restore pending | M5Stack documents M5Burner recovery for the official K151. Verify availability of the matching image and recovery on the unit before changing firmware. |
| Local HTTPS voice bench | Passed in WAV loopback | Windows localhost returned valid WAV for requests marked `en` and `id` over verified TLS. This run verified the STT, OpenRouter and TTS handoffs with simulated provider responses. |
| USB configuration recovery | Verified backup and readback | Read the actual NVS partition at `0x9000`, size `0x4000`, twice with matching hashes. The candidate preserved all 25 other values and set `wifi:ota_url`. Wrote only sectors `0xa000` and `0xb000` and verified the full partition digest. The original backup remains in the ignored `r0/.local` directory for USB rollback. |
| K151-to-Sanding local voice | Passed, one physical turn | The factory firmware discovered the Sanding bridge at `192.168.0.10:8765`, opened a v1 WebSocket session, and completed an Opus-to-WAV-to-Opus round trip through the localhost HTTPS bench. The owner heard “blue notebook” played back on the robot. |
| PC-only live cloud voice | Passed, one synthetic turn per language | The OpenRouter STT, LLM, and TTS pipeline transcribed both arithmetic questions, answered 19 in the requested language, and returned valid WAV. Full response time measured 6.13 s in English and 5.56 s in Indonesian. Speech synthesis took 4.19 s and 4.01 s respectively. These are two batch PC measurements. Measure first audible speech and p95 on the robot separately. |
| Device-to-VPS setup (2026-12-11) | Configured and verified before test | Stopped the local bridge and voice server and verified zero listeners on their bench ports. Two USB reads of NVS (`0x9000`, `0x4000`) matched. Saved a separate pre-VPS backup alongside the original factory backup. The candidate changed `wifi:ota_url` only, preserved 26 other values, and differed in sector `0xb000` only. Wrote that sector and verified the full partition digest before reboot. |
| Device-to-VPS discovery and WSS (2026-12-11) | Blocked on device connection | The PC verified the certificate on `sanding.thelabs.id` and received HTTP `401` on the unauthenticated WebSocket upgrade route. The robot serial log at 115200 with DTR/RTS disabled reported `esp-tls: [sock=54] select() timeout`, followed by `EspSsl: Failed to connect to sanding.thelabs.id:443: Connection timed out (timeout, native=32774)`. No mbedTLS handshake error was logged. Successful discovery and WSS on the robot were unverified. |
| K151 live cloud voice and failure behavior (2026-12-11) | Blocked on discovery | The VPS test was paused at the connection failure. No usable live VPS reply, per-turn timing, provider result, or VPS interruption and reconnect result was recorded. |
| Device-to-VPS rollback (2026-12-11) | Restored and verified | Restored the pre-VPS NVS snapshot, verified its full digest, and rebooted. Wrote no firmware image. Verified zero listeners on the local bench ports after rollback. |
| VPS DNS follow-up (2026-12-11) | PC resolver checked | The router at `192.168.0.1` returned `177.202.251.23` for the absolute hostname in the A query started at `06:21:19.964 UTC`. The AAAA query timed out. `curl https://api.ipify.org` returned `104.28.236.81` with WARP connected. The Wi-Fi-bound retry failed, so the native ISP egress IP was unverified. Passive serial from `06:21:04.042` to `06:21:13.146 UTC` showed no VPS DNS or connection attempt. The restored snapshot points to the local bridge and no NVS write was made during this follow-up. |
| VPS Wi-Fi follow-up without WARP (2026-12-11) | PC reached the VPS directly | At about `06:29:04 UTC`, `curl https://api.ipify.org` returned `118.137.15.212` from the PC's Wi-Fi interface. A TLS-verified upgrade request from the same interface to `177.202.251.23` returned HTTP `401` without credentials. The router and default DNS resolver both returned `177.202.251.23`. WARP reported disconnected. No robot connection test was attempted during this check. |
| Device-to-VPS retry, provisioning and discovery (2026-12-11) | Passed | Two fresh NVS reads matched. Reapplied the audited `wifi:ota_url` change by writing sector `0xb000` only, verified the full NVS digest and rebooted at `13:35:37.371 WIB`. COM3 at 115200 showed the robot on Wi-Fi at `192.168.0.24` and a valid certificate. HTTPS to `sanding.thelabs.id:443` was established at `13:36:05.477 WIB`, and the OTA response was processed. The original factory backup and firmware image were preserved. The local bench ports had no listeners. |
| Device-to-VPS retry, WSS (2026-12-11) | Passed | On tap, COM3 recorded `wss://sanding.thelabs.id/xiaozhi/v1/` at `13:37:05.048 WIB`. The device validated the certificate and completed the WebSocket handshake at `13:37:07.839 WIB` (`06:37:07.839 UTC`). The server returned a session ID and the device entered listening. It disconnected at `13:37:16.942 WIB`. A second tap opened a new TLS-validated session at `13:37:37.753 WIB` (`06:37:37.753 UTC`) and the device entered listening again. The device log did not expose the resolved VPS IP. The PC's router lookup returned `177.202.251.23` separately. |
| Device-to-VPS retry, audible reply (2026-12-11) | Reply heard, latency unmeasured | The owner reported that the green listening light came on and the robot answered the question, with a long wait. The transcript, exact answer, and end-of-speech-to-first-audio timing were unrecorded. |
| VPS latency follow-up (2026-12-11) | Connection timing measured | COM3 observed a new connection at `13:42:37.727 WIB` and the listening state at `13:42:40.587 WIB`, a 2.86 s interval. The WSS log reported 2.80 s for the handshake path. A separate speaking transition was observed earlier in the capture. No end-of-speech timestamp was captured for either turn. |
| Green listening light after speech (2026-12-11) | Recognition unconfirmed for the reported turn | The owner reported that green persisted after the question ended. A passive COM3 capture from `13:47:02.743` to `13:47:18.762 WIB` showed no end-of-speech, recognition, or speaking event. The current bridge waits for the WAV reply and Opus conversion before sending `tts.start`, so the light alone cannot distinguish capture from cloud processing. |
| Restore original settings (2026-12-11) | Passed | Verified firmware v1.6.2 from the OTA image header and preserved a verified backup of the pre-restore settings. Restored the original pre-Sanding NVS at `0x9000`, verified its digest and rebooted. Wrote no firmware image. The English timing batch ended with zero saved trials, so no device p50 or p95 was calculated. |
| Factory voice after restore | Faster, owner-observed | The owner reports that the original setup answers much faster. This is a qualitative comparison. Timing on the same device with the same prompts remains open. |
| StackChan World MCP access point | Visible and Offline, owner-observed | A `wss://` access point is visible on the paired account. Next, run the [VPS connector experiment](FACTORY-VOICE-MCP.md). The test still needs evidence of discovery, tool invocation and an audible result. |
| Direct VPS turns, server-side timing (2026-12-11) | Six completed turns, over target | The VPS bridge measured 5.6 to 14.3 s from detected end of speech to the first reply audio. Endpointing adds 0.72 s. For two turns with stage timing, STT took 1.24 and 2.51 s, the LLM 0.76 and 0.70 s, and Gemini 2.5 Flash TTS 3.63 s for 3.8 s of audio and 7.38 s for 6.2 s of audio. Opus encoding took 0.03 s. The bridge waits for complete TTS audio before sending any. These are server-side figures, not device-measured first audible speech. |
| Factory voice MCP on the VPS (2026-12-11) | Passed in English | The VPS connector came online and XiaoZhi discovered `sanding_next_reminder`. Five logged invocations returned the current synthetic label, which the robot spoke. See [results](FACTORY-VOICE-MCP.md#results-2026-12-11). |

## Local HTTPS voice bench

The first endpoint runs on the development PC while a VPS is unavailable. The [voice bench](../r0/voice_server.py) uses Python's standard library and binds to `127.0.0.1`. `GET /healthz` reports the selected mode. `POST /v1/voice` accepts one 16-bit mono PCM WAV up to 30 seconds and returns a WAV. Set `X-Sanding-Language` to `en` or `id`. Loopback mode echoes the recording for a transport check. Cloud mode adds transcription, a reply and synthesis, with stage timings in `Server-Timing`. Neither bench mode writes audio or transcripts to disk.

On Windows with Git for Windows, generate a short-lived certificate in the Git-ignored `r0/.local` directory. Give the client the public certificate directly so it can verify TLS. Generate the files on first run or when the certificate expires.

```powershell
$benchDir = Join-Path (Get-Location).Path 'r0\.local'
New-Item -ItemType Directory -Force -Path $benchDir | Out-Null
$gitRoot = Split-Path (Split-Path (Get-Command git).Source)
$openssl = Join-Path $gitRoot 'mingw64\bin\openssl.exe'
$cert = Join-Path $benchDir 'localhost.pem'
$key = Join-Path $benchDir 'localhost-key.pem'
& $openssl req -x509 -newkey rsa:2048 -sha256 -noenc -days 7 -subj '/CN=localhost' -addext 'subjectAltName=DNS:localhost,IP:127.0.0.1' -keyout $key -out $cert
python -B r0/voice_server.py --cert $cert --key $key
```

From another shell, set `$cert` to the public certificate path and `$wav` to a synthetic test WAV. The input and output named in this example are client files.

```powershell
curl.exe --cacert $cert https://localhost:8443/healthz
curl.exe --cacert $cert -H 'Content-Type: audio/wav' -H 'X-Sanding-Language: id' --data-binary ('@' + $wav) --output reply.wav https://localhost:8443/v1/voice
```

For the OpenRouter cloud bench, put `OPENROUTER_PAYG_API_KEY` in the Git-ignored repository `.env`, set `SANDING_R0_SPEECH_PROVIDER=openrouter`, and give the server a separate `SANDING_R0_TOKEN` for local authentication. Start with `--mode cloud --port 8444` to keep the StackChan loopback bench on port 8443 during PC-only testing. Send `Authorization: Bearer <bench token>` on the voice request. This uses Whisper Large V3 Turbo for transcription, Gemini 2.5 Flash Lite for replies, and Gemini 2.5 Flash TTS with Kore for WAV synthesis. All three calls use OpenRouter. Override the models with `SANDING_R0_STT_MODEL`, `SANDING_R0_LLM_MODEL`, `SANDING_R0_TTS_MODEL` and `SANDING_R0_TTS_VOICE` as needed. If you select `SANDING_R0_SPEECH_PROVIDER=openai`, supply `OPENAI_API_KEY` and explicit STT/TTS model and voice settings. OpenRouter still handles the LLM. Keep provider keys out of Git and use synthetic audio for initial tests. [OpenRouter Audio APIs](https://openrouter.ai/blog/announcements/announcing-audio-apis/) · [OpenAI Audio API](https://developers.openai.com/api/reference/resources/audio)

## StackChan LAN bridge

The [bridge](../r0/stackchan_bridge.py) accepts the K151's XiaoZhi v1 discovery and WebSocket audio, converts Opus to WAV for the localhost HTTPS bench, then converts its reply back to Opus. Install `av==16.1.0` and `aiohttp==3.14.5` into an isolated environment or the ignored bench directory. Generate distinct random `pairing_code` and `device_token` strings in a local JSON file and supply it with `--pairing-file`. The file and the resulting discovery URL are credentials for this bench. `GET /healthz` reports anonymous discovery, session and turn counters. The discovery response supplies a WebSocket address and token. It carries no firmware update.

For local loopback, bind `--host` to the private LAN IPv4 address and pass `--voice-ca` pointing at the localhost public certificate. For live voice, start the HTTPS voice bench in cloud mode. Set the same `SANDING_R0_TOKEN` for the bridge, provide `--cert` and `--key` for the device-facing TLS listener, and use `--device-hostname` when the certificate identifies a DNS name instead of the bind address. The device must resolve and trust that endpoint. Set `--language en` or `--language id` for each bilingual test pass. The LAN loopback does not establish the R0 VPS/TLS gate.

The stock device on this unit had no visible custom URL field. USB provisioning uses the existing `wifi:ota_url` override in XiaoZhi. Keep the verified original settings partition for rollback. The saved address is tied to this PC's current Wi-Fi IP for the loopback test. [M5Stack v1.6.2 source baseline](https://github.com/m5stack/StackChan/pull/128) · [XiaoZhi v2.5.2 OTA configuration](https://github.com/78/xiaozhi-esp32/blob/v2.5.2/main/ota.cc) · [XiaoZhi v2.5.2 WebSocket protocol](https://github.com/78/xiaozhi-esp32/blob/v2.5.2/docs/websocket.md)

## Firmware routes to compare on K151

| Route | Confirmed from upstream | Bench check still needed |
|---|---|---|
| Official/XiaoZhi-based | The source exposes separate settings for the StackChan backend and XiaoZhi service discovery. The current device has a working behavioral baseline. | Check how a test build discovers the Sanding voice endpoint and whether it preserves touch, wake, interruption and local controls. |
| Community Stack-chan | The community publishes an M5StackChan CoreS3 firmware target and documents a XiaoZhi v1-compatible ChatService. | Check whether the selected MOD connects over the intended secure transport and preserves the same controls on this K151. |

The official-based direct route has completed a VPS connection and one audible response on this K151. Keep it for comparison if the factory experiment leaves gaps in latency, privacy, owned identity, or reminder delivery. The community route is another option if direct firmware work is needed. The next factory experiment uses the existing vendor pairing and a separate VPS connector.

## Test order

The numbered steps below apply to the direct voice comparison. For the next test on the restored factory setup, follow the [factory voice and MCP procedure](FACTORY-VOICE-MCP.md).

1. **Inventory and baseline.** Record the SKU, firmware, installation route, and USB port. With the existing firmware, check touch, microphone, speaker or voice playback, and bounded servo movement. Record what the firmware can demonstrate and any missing control. Confirm the matching factory image, recovery tool and procedure. Preserve the current image or configuration when supported before any firmware change.
2. **Select a test route.** Compare an official/XiaoZhi-based adapter against a compatible community MOD for the observed unit. The official firmware has separate StackChan backend and XiaoZhi service-discovery settings. Verify the actual voice destinations and dependencies for each candidate. Prefer reuse if an adapter can preserve authentication, expiry, sequencing and local stop/mute.
3. **Demonstrate the VPS path.** Use a TLS endpoint and test credentials. With the device connected to Wi-Fi, demonstrate touch → captured speech → VPS → cloud STT/LLM/TTS → first audible reply in English and Indonesian. Repeat with the development PC out of the runtime path. Record firmware version, provider/model identifiers, codec, sample rates, heap or buffer observations where available, and cost per turn. Use test utterances and avoid retaining raw audio or logging credentials.
4. **Verify failure behavior.** Interrupt playback locally, mute capture, and check bounded motion. Repeat stop/mute with the network unavailable. Disconnect during a turn and reconnect. Verify that staged audio and commands do not replay, and that revoked credentials cannot reconnect or keep an active session. Evaluate local wake activation and record any false starts. If wake is unavailable, obtain owner approval for a touch-only pilot.
5. **Record the result.** Record which procedure can be repeated and whether recovery was verified. Select a firmware/transport route only with evidence from this unit. Mark any blocked check and its dependency. Advance to R1 after the bilingual VPS path, local controls, reconnect and recovery pass, with any wake-word fallback approved.

## Bilingual voice observations

Use synthetic phrases with easily checked meaning. Repeat the same phrases when comparing candidates. Here are four starter cases.

| Language | Utterance | Expected intent |
|---|---|---|
| English | What is twelve plus seven? | Give 19. |
| English | Repeat these two words: blue notebook. | Repeat both words. |
| Indonesian | Berapa dua belas ditambah tujuh? | Give 19 in Indonesian. |
| Indonesian | Ulangi dua kata ini: buku biru. | Repeat both words. |

Record one row per attempt with the route, language, firmware and provider, expected and observed reply, activation-to-local-feedback time, end-of-utterance-to-first-substantive-audio time, and pass or failure reason. Measure substantive speech separately from earcons or filler. Compare ordinary factory turns, factory turns with a Sanding call, and direct VPS turns as separate samples using comparable conditions. Count failures and timeouts in task success. Report the number of timed replies with p50 and p95. Aim for at least 20 completed timed replies per language and route for an exploratory p95. The draft p95 target is five seconds. Choose a separate local-feedback target after the baseline.

### English robot replies recorded so far

| Route | What the owner heard | Timing evidence |
|---|---|---|
| Local playback bench | “blue notebook” played back on the K151, per owner. | Untimed. Local echo is outside the live VPS latency sample. |
| VPS, K151 v1.6.2 | For “What is twelve plus seven?”, the owner recalls that the robot repeated the question and then gave an answer. The owner did not recall the wording or value. | Untimed after the end of speech. Exclude from p50 and p95. |

## Upstream references

- [M5Stack StackChan hardware, factory firmware and troubleshooting](https://docs.m5stack.com/en/StackChan)
- [Official firmware server configuration](https://github.com/m5stack/StackChan/blob/main/firmware/main/Kconfig.projbuild)
- [Community firmware releases and supported device targets](https://github.com/stack-chan/stack-chan/releases)
