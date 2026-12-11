# R0 StackChan feasibility

**Status:** The K151 on firmware v1.6.2 passed the hardware baseline and a local voice round trip through Sanding. The owner confirmed close-range wake-word activation and heard the local playback. Both PC-only live cloud voice turns passed. Live cloud voice on the K151 and the VPS deployment remain open.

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
| Default wake word | Passed at close range, owner-observed | After an initial failure, the owner confirmed that “Hi, StackChan” activates the current firmware when spoken close to the device. Usable distance and repeatability are unmeasured. Recheck local wake on the selected Sanding firmware route. |
| Local interruption and reconnect | Pending | No stop result was reported. Test local mute and stop under network loss and reconnect on the selected Sanding route. |
| Factory recovery | Procedure located, restore pending | M5Stack documents M5Burner recovery for the official K151. Verify availability of the matching image and recovery on the unit before changing firmware. |
| Local HTTPS voice bench | Passed in WAV loopback | Windows localhost returned valid WAV for requests marked `en` and `id` over verified TLS. Simulated provider responses verified the STT, OpenRouter and TTS handoffs. Live provider checks are pending. |
| USB configuration recovery | Verified backup and readback | Read the actual NVS partition at `0x9000`, size `0x4000`, twice with matching hashes. The candidate preserved all 25 other values and set `wifi:ota_url`. Wrote only sectors `0xa000` and `0xb000` and verified the full partition digest. The original backup remains in the ignored `r0/.local` directory for USB rollback. |
| K151-to-Sanding local voice | Passed, one physical turn | The factory firmware discovered the Sanding bridge at `192.168.0.10:8765`, opened a v1 WebSocket session, and completed an Opus-to-WAV-to-Opus round trip through the localhost HTTPS bench. The owner heard “blue notebook” played back on the robot. |
| PC-only live cloud voice | Passed, one synthetic turn per language | The OpenRouter STT, LLM, and TTS pipeline transcribed both arithmetic questions, answered 19 in the requested language, and returned valid WAV. Full response time measured 6.13 s in English and 5.56 s in Indonesian. Speech synthesis took 4.19 s and 4.01 s respectively. These are two batch PC measurements. Measure first audible speech and p95 on the robot separately. |
| K151 live cloud voice | Pending | Configure provider credentials and a device-trusted TLS hostname or address. Verify English and Indonesian turns on the actual device. |
| Device-to-VPS and cloud voice | Blocked on test VPS | The owner reported that a test VPS is not yet available. Once one is available, identify its TLS endpoint, speech providers and a test budget. Run the bilingual hardware checks with synthetic utterances. |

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

Start the custom-endpoint comparison with the official-based route if its build and recovery artifacts are available. Keep the community route as an alternative. The factory cloud interaction establishes a hardware baseline. The Sanding gate needs a separate, observed connection to the designated VPS with the PC out of the runtime path.

## Test order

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

Record one row per attempt with the language, firmware and provider, expected and observed intent, activation-to-local-feedback time, end-of-utterance-to-first-substantive-audio time, and pass or failure reason. Count attempts and successes per language. For latency, report sample count and p50 and p95 per language so a small sample is recognizable as exploratory. The draft p95 target for substantive audio is five seconds. Choose a separate local-feedback target after the baseline.

## Upstream references

- [M5Stack StackChan hardware, factory firmware and troubleshooting](https://docs.m5stack.com/en/StackChan)
- [Official firmware server configuration](https://github.com/m5stack/StackChan/blob/main/firmware/main/Kconfig.projbuild)
- [Community firmware releases and supported device targets](https://github.com/stack-chan/stack-chan/releases)
