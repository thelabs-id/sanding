"""Sanding R0 bridge for XiaoZhi WebSocket v1 on a private bench network."""

import argparse
import asyncio
import hmac
import io
import ipaddress
import json
import os
import re
import ssl
import uuid
import wave
from array import array
from contextlib import suppress
from pathlib import Path

import av
from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

from voice_server import LANGUAGES, MAX_AUDIO_BYTES

RATE = 16000
FRAME_MS = 60
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2
AUDIO = {"format": "opus", "sample_rate": RATE, "channels": 1, "frame_duration": FRAME_MS}
PRIVATE_NETWORKS = tuple(map(ipaddress.ip_network, ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def wav_from_pcm(pcm):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return output.getvalue()


def opus_from_wav(wav):
    encoder = av.CodecContext.create("libopus", "w")
    encoder.layout = "mono"
    encoder.sample_rate = RATE
    encoder.format = "s16"
    encoder.options = {"frame_duration": str(FRAME_MS)}
    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    pcm = bytearray()
    with av.open(io.BytesIO(wav), format="wav") as source:
        for decoded in source.decode(audio=0):
            for frame in resampler.resample(decoded):
                pcm.extend(bytes(frame.planes[0])[:frame.samples * 2])
        for frame in resampler.resample(None):
            pcm.extend(bytes(frame.planes[0])[:frame.samples * 2])
    for offset in range(0, len(pcm), FRAME_BYTES):
        frame = av.AudioFrame(format="s16", layout="mono", samples=FRAME_BYTES // 2)
        frame.sample_rate = RATE
        frame.planes[0].update(bytes(pcm[offset:offset + FRAME_BYTES]).ljust(FRAME_BYTES, b"\0"))
        yield from (bytes(packet) for packet in encoder.encode(frame))
    yield from (bytes(packet) for packet in encoder.encode(None))


class Capture:
    def __init__(self):
        self.decoder = av.CodecContext.create("opus", "r")
        self.decoder.layout = "mono"
        self.resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
        self.audio = bytearray()
        self.voiced = 0
        self.quiet = 0

    def append(self, packet):
        for decoded in self.decoder.decode(av.Packet(packet)):
            for frame in self.resampler.resample(decoded):
                pcm = bytes(frame.planes[0])[:frame.samples * 2]
                samples = array("h", pcm)
                self.audio.extend(pcm)
                if sum(sample * sample for sample in samples) > len(samples) * 240**2:
                    self.voiced += len(samples)
                    self.quiet = 0
                else:
                    self.quiet += len(samples)

    def complete(self):
        return (
            len(self.audio) >= RATE * 2 * 18
            or self.voiced >= RATE * 0.18 and self.quiet >= RATE * 0.72
        )


def control(frame):
    try:
        data = json.loads(frame)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def matches(received, expected):
    return hmac.compare_digest(received.encode(), expected.encode())


async def run_bridge(args, config, backend_tls, device_tls):
    scheme, socket_scheme = ("https", "wss") if device_tls else ("http", "ws")
    advertised_host = args.device_hostname or args.host
    url = args.public_url or f"{socket_scheme}://{advertised_host}:{args.port}/xiaozhi/v1/"
    active = asyncio.Lock()
    discovery_count = 0
    connection_count = 0
    completed_turns = 0
    voice_token = os.getenv("SANDING_R0_TOKEN")

    async with ClientSession(timeout=ClientTimeout(total=75)) as client:
        async def health(_):
            return web.json_response({"status": "ok", "discoveries": discovery_count, "device_sessions": connection_count,
                                      "completed_turns": completed_turns})

        async def provision(request):
            nonlocal discovery_count
            if not matches(request.match_info["code"], config["pairing_code"]):
                raise web.HTTPNotFound()
            await request.read()
            discovery_count += 1
            return web.json_response({"websocket": {"url": url, "token": config["device_token"], "version": 1}},
                                     headers={"Cache-Control": "no-store"})

        async def device(request):
            nonlocal connection_count, completed_turns
            if not matches(request.headers.get("Authorization", ""), f'Bearer {config["device_token"]}'):
                raise web.HTTPUnauthorized()
            if request.headers.get("Protocol-Version") != "1":
                raise web.HTTPBadRequest(text="Use XiaoZhi WebSocket protocol version 1.")
            if active.locked():
                raise web.HTTPServiceUnavailable(text="The voice bench already has a session.")

            async with active:
                socket = web.WebSocketResponse(max_msg_size=8192, heartbeat=20, compress=False)
                await socket.prepare(request)
                try:
                    first = await socket.receive(timeout=8)
                except TimeoutError:
                    await socket.close(code=1008)
                    return socket
                hello = control(first.data) if first.type is WSMsgType.TEXT else {}
                if (hello.get("type") != "hello" or hello.get("transport") != "websocket"
                        or hello.get("version") != 1 or hello.get("audio_params") != AUDIO):
                    await socket.close(code=1008, message=b"Expected v1 mono Opus/16kHz/60ms hello")
                    return socket

                session = uuid.uuid4().hex
                connection_count += 1
                await socket.send_json({"type": "hello", "transport": "websocket",
                                        "session_id": session, "audio_params": AUDIO})
                capture = None
                reply = None
                finished = False

                async def state(value):
                    await socket.send_json({"type": "tts", "state": value, "session_id": session})

                async def play(wav):
                    nonlocal completed_turns
                    headers = {"Content-Type": "audio/wav", "X-Sanding-Language": args.language}
                    if voice_token:
                        headers["Authorization"] = f"Bearer {voice_token}"
                    try:
                        async with client.post(f"https://127.0.0.1:{args.voice_port}/v1/voice", data=wav,
                                               headers=headers, ssl=backend_tls) as response:
                            response.raise_for_status()
                            result = bytearray()
                            async for block in response.content.iter_chunked(65536):
                                result.extend(block)
                                if len(result) > MAX_AUDIO_BYTES:
                                    raise ValueError("Voice response too large")
                        packets = await asyncio.to_thread(lambda: list(opus_from_wav(result)))
                        if not packets:
                            raise ValueError("Empty voice response")
                        await state("start")
                        for packet in packets:
                            await socket.send_bytes(packet)
                            await asyncio.sleep(FRAME_MS / 1000)
                        await state("stop")
                        completed_turns += 1
                        await asyncio.sleep(0.25)
                        await socket.close()
                    except (ClientError, OSError, ValueError, av.FFmpegError):
                        await socket.close(code=1011, message=b"Sanding voice backend failed")

                try:
                    async for frame in socket:
                        if frame.type is WSMsgType.TEXT:
                            message = control(frame.data)
                            if message.get("type") == "abort":
                                if reply and not reply.done():
                                    reply.cancel()
                                    await state("stop")
                                await socket.close()
                                break
                            if message.get("type") != "listen" or finished:
                                continue
                            if message.get("state") in {"start", "detect"}:
                                capture = Capture()
                                continue
                            if message.get("state") != "stop" or capture is None:
                                continue
                        elif frame.type is WSMsgType.BINARY and capture is not None and not finished:
                            if not 0 < len(frame.data) <= 1275:
                                await socket.close(code=1009)
                                break
                            try:
                                capture.append(frame.data)
                            except av.FFmpegError:
                                await socket.close(code=1007)
                                break
                            if not capture.complete():
                                continue
                        else:
                            continue
                        finished = True
                        if not capture.voiced:
                            await socket.close()
                            break
                        reply = asyncio.create_task(play(wav_from_pcm(capture.audio)))
                        capture = None
                finally:
                    if reply:
                        reply.cancel()
                        with suppress(asyncio.CancelledError, ConnectionError):
                            await reply
                return socket

        app = web.Application(client_max_size=65536)
        app.add_routes([web.get("/healthz", health), web.post("/xiaozhi/ota/{code}/", provision),
                        web.get("/xiaozhi/v1/", device)])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, args.host, args.port, ssl_context=device_tls).start()
            print(f"Sanding R0 StackChan bridge: {scheme}://{args.host}:{args.port}/healthz", flush=True)
            await asyncio.Future()
        finally:
            await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, type=ipaddress.IPv4Address)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--voice-port", type=int, default=8443)
    parser.add_argument("--voice-ca", required=True)
    parser.add_argument("--pairing-file", required=True, type=Path)
    parser.add_argument("--language", choices=LANGUAGES, default="en")
    parser.add_argument("--device-hostname", help="DNS name the StackChan uses to reach the TLS listener")
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--public-url", help="wss:// URL the StackChan uses when a TLS reverse proxy fronts the bridge")
    args = parser.parse_args()
    if not any(args.host in subnet for subnet in PRIVATE_NETWORKS):
        parser.error("Select a private bench-network address.")
    if bool(args.cert) != bool(args.key):
        parser.error("Provide both --cert and --key for the device-facing connection.")
    if args.device_hostname and (not args.cert or not re.fullmatch(
        r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", args.device_hostname
    )):
        parser.error("A device hostname must be a DNS name and requires TLS.")
    if args.public_url and (args.cert or args.device_hostname or not re.fullmatch(
        r"wss://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/xiaozhi/v1/", args.public_url
    )):
        parser.error("--public-url must be wss://<host>/xiaozhi/v1/ and replaces --cert and --device-hostname.")
    if os.getenv("SANDING_R0_TOKEN") and not (args.cert or args.public_url):
        parser.error("Use a device-trusted certificate to exercise the authenticated cloud voice bench.")
    config = json.loads(args.pairing_file.read_text(encoding="utf-8-sig"))
    for name in ("device_token", "pairing_code"):
        if len(config.get(name, "")) < 24 or not config[name].replace("-", "").replace("_", "").isalnum():
            parser.error(f"Invalid {name} in pairing file.")
    backend_tls = ssl.create_default_context(cafile=args.voice_ca)
    device_tls = None
    if args.cert:
        device_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        device_tls.minimum_version = ssl.TLSVersion.TLSv1_2
        device_tls.load_cert_chain(args.cert, args.key)
    args.host = str(args.host)
    try:
        asyncio.run(run_bridge(args, config, backend_tls, device_tls))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
