"""Local HTTPS voice bench for Sanding R0. Run with Python 3.11 or later."""

import argparse
import base64
import hmac
import io
import json
import os
import ssl
import time
import uuid
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_AUDIO_BYTES = 4 * 1024 * 1024
LANGUAGES = {"en": "English", "id": "Indonesian"}
OPENAI_AUDIO = "https://api.openai.com/v1/audio"
OPENROUTER = "https://openrouter.ai/api/v1"
OPENROUTER_CHAT = f"{OPENROUTER}/chat/completions"
CONFIG_NAMES = {
    "OPENAI_API_KEY", "OPENROUTER_API_KEY", "OPENROUTER_PAYG_API_KEY",
    "SANDING_R0_TOKEN", "SANDING_R0_LLM_MODEL", "SANDING_R0_STT_MODEL",
    "SANDING_R0_TTS_MODEL", "SANDING_R0_TTS_VOICE", "SANDING_R0_SPEECH_PROVIDER",
}


def bench_config(path):
    values = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.strip().removeprefix("export ").partition("=")
            if not sep or name.strip() not in CONFIG_NAMES:
                continue
            value = value.strip()
            if value.startswith(('"', "'")) and value.endswith(value[0]):
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].rstrip()
            if value:
                values[name.strip()] = value
    values.update({name: os.environ[name] for name in CONFIG_NAMES if os.getenv(name)})
    if "OPENROUTER_PAYG_API_KEY" in values:
        values["OPENROUTER_API_KEY"] = values["OPENROUTER_PAYG_API_KEY"]
    return values


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_wav(data):
    return data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def validate_input(data):
    if not is_wav(data):
        raise ValueError("Send a PCM WAV file.")
    try:
        with wave.open(io.BytesIO(data), "rb") as recording:
            rate = recording.getframerate()
            frames = recording.getnframes()
            if recording.getsampwidth() != 2 or recording.getnchannels() != 1:
                raise ValueError("Use 16-bit mono PCM WAV.")
            if rate not in (8000, 16000, 24000, 44100, 48000) or not 0 < frames <= rate * 30:
                raise ValueError("Use a supported sample rate and a recording up to 30 seconds.")
            if len(recording.readframes(frames)) != frames * 2:
                raise ValueError("The WAV recording is truncated.")
    except (EOFError, wave.Error) as error:
        raise ValueError("Send a valid PCM WAV file.") from error


class CloudVoice:
    def __init__(self, config):
        self.config = config
        self.speech_provider = config.get("SANDING_R0_SPEECH_PROVIDER", "openai")
        self.http = build_opener(NoRedirect())

    def post(self, url, token, data, content_type="application/json"):
        if content_type == "application/json":
            data = json.dumps(data).encode()
        request = Request(url, data, {
            "Authorization": f"Bearer {token}",
            "Content-Type": content_type,
        })
        try:
            with self.http.open(request, timeout=20) as response:
                body = response.read(MAX_AUDIO_BYTES + 1)
        except HTTPError as error:
            status = error.code
            error.close()
            stage = url.rsplit("/", 1)[-1]
            raise ProviderRejected(stage, status) from None
        if len(body) > MAX_AUDIO_BYTES:
            raise ValueError("Provider response limit exceeded.")
        return body

    def transcribe(self, wav, language):
        config = self.config
        if self.speech_provider == "openrouter":
            body = self.post(f"{OPENROUTER}/audio/transcriptions", config["OPENROUTER_API_KEY"], {
                "model": config["SANDING_R0_STT_MODEL"],
                "language": language,
                "input_audio": {"data": base64.b64encode(wav).decode("ascii"), "format": "wav"},
            })
            return json.loads(body)["text"].strip()

        boundary = uuid.uuid4().hex
        form = b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
            for name, value in (("model", config["SANDING_R0_STT_MODEL"]), ("language", language))
        )
        form += (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="turn.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n'
        ).encode() + wav + f"\r\n--{boundary}--\r\n".encode()

        body = self.post(
            f"{OPENAI_AUDIO}/transcriptions", config["OPENAI_API_KEY"], form,
            f"multipart/form-data; boundary={boundary}",
        )
        return json.loads(body)["text"].strip()

    def synthesize(self, text):
        config = self.config
        payload = {"model": config["SANDING_R0_TTS_MODEL"], "voice": config["SANDING_R0_TTS_VOICE"],
                   "input": text, "response_format": "wav"}
        if self.speech_provider == "openrouter":
            return self.post(f"{OPENROUTER}/audio/speech", config["OPENROUTER_API_KEY"], payload)
        return self.post(f"{OPENAI_AUDIO}/speech", config["OPENAI_API_KEY"], payload)

    def run(self, wav, language):
        config = self.config
        started = time.monotonic()
        transcript = self.transcribe(wav, language)
        transcribed = time.monotonic()
        if not transcript:
            raise NoSpeech
        completion = json.loads(self.post(OPENROUTER_CHAT, config["OPENROUTER_API_KEY"], {
            "model": config["SANDING_R0_LLM_MODEL"],
            "max_tokens": 100,
            "messages": [
                {"role": "system", "content": f"Answer in one short, natural sentence in {LANGUAGES[language]}."},
                {"role": "user", "content": transcript},
            ],
        }))["choices"][0]["message"]["content"].strip()
        answered = time.monotonic()
        if not completion:
            raise ValueError("Provider returned an empty reply.")
        audio = self.synthesize(completion)
        if not is_wav(audio):
            raise ValueError("Provider did not return WAV audio.")
        return audio, {
            "stt": transcribed - started,
            "llm": answered - transcribed,
            "tts": time.monotonic() - answered,
        }


class NoSpeech(Exception):
    pass


class ProviderRejected(Exception):
    def __init__(self, stage, status):
        super().__init__(f"Voice provider rejected {stage} (HTTP {status}).")


class VoiceHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(15)
        super().setup()

    def log_message(self, *_):
        pass

    def respond(self, status, body, content_type="application/json", timings=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if timings:
            self.send_header("Server-Timing", ", ".join(
                f"{stage};dur={seconds * 1000:.1f}" for stage, seconds in timings.items()
            ))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, status, message):
        self.respond(status, json.dumps({"error": message}).encode())

    def do_GET(self):
        if self.path != "/healthz":
            return self.fail(404, "Route not found.")
        self.respond(200, json.dumps({"status": "ok", "mode": self.server.mode}).encode())

    def do_POST(self):
        if self.path != "/v1/voice":
            return self.fail(404, "Route not found.")
        token = self.server.token
        supplied = self.headers.get("Authorization", "").encode()
        if token and not hmac.compare_digest(supplied, f"Bearer {token}".encode()):
            return self.fail(401, "Valid bench token required.")
        if self.headers.get_content_type() not in ("audio/wav", "audio/x-wav"):
            return self.fail(415, "Send audio/wav.")
        language = self.headers.get("X-Sanding-Language")
        if language not in LANGUAGES:
            return self.fail(400, "X-Sanding-Language must be en or id.")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.fail(411, "Content-Length is required.")
        if not 0 < size <= MAX_AUDIO_BYTES:
            return self.fail(413, "WAV must be between 1 byte and 4 MiB.")
        try:
            audio = self.rfile.read(size)
        except TimeoutError:
            return self.fail(408, "Audio upload timed out.")
        if len(audio) != size:
            return self.fail(400, "Audio upload is incomplete.")
        try:
            validate_input(audio)
        except ValueError as error:
            return self.fail(400, str(error))

        if self.server.voice is None:
            return self.respond(200, audio, "audio/wav")
        try:
            reply, timings = self.server.voice.run(audio, language)
        except NoSpeech:
            return self.fail(422, "Speech was not detected.")
        except ProviderRejected as error:
            return self.fail(502, str(error))
        except (URLError, OSError, ValueError, KeyError, IndexError, AttributeError, TypeError):
            return self.fail(502, "A voice provider failed. Check provider configuration and availability.")
        self.respond(200, reply, "audio/wav", timings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("loopback", "cloud"), default="loopback")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--env-file", type=Path, default=Path(__file__).resolve().parents[1] / ".env")
    args = parser.parse_args()
    token = os.getenv("SANDING_R0_TOKEN", "")
    voice = None
    if args.mode == "cloud":
        config = bench_config(args.env_file)
        provider = config.get("SANDING_R0_SPEECH_PROVIDER", "openai" if config.get("OPENAI_API_KEY") else "openrouter")
        if provider not in ("openai", "openrouter"):
            parser.error("SANDING_R0_SPEECH_PROVIDER must be openai or openrouter.")
        config["SANDING_R0_SPEECH_PROVIDER"] = provider
        config.setdefault("SANDING_R0_LLM_MODEL", "google/gemini-2.5-flash-lite")
        if provider == "openrouter":
            config.setdefault("SANDING_R0_STT_MODEL", "openai/whisper-large-v3-turbo")
            config.setdefault("SANDING_R0_TTS_MODEL", "google/gemini-2.5-flash-tts")
            config.setdefault("SANDING_R0_TTS_VOICE", "Kore")
        required = ["SANDING_R0_TOKEN", "OPENROUTER_API_KEY", "SANDING_R0_STT_MODEL",
                    "SANDING_R0_TTS_MODEL", "SANDING_R0_TTS_VOICE"]
        if provider == "openai":
            required.append("OPENAI_API_KEY")
        missing = [name for name in required if not config.get(name)]
        if missing:
            parser.error("Missing configuration: " + ", ".join(missing))
        token = config["SANDING_R0_TOKEN"]
        voice = CloudVoice(config)

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(args.cert, args.key)
    with HTTPServer(("127.0.0.1", args.port), VoiceHandler) as server:
        server.mode = args.mode
        server.token = token
        server.voice = voice
        server.socket = tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        print(f"Sanding R0 {args.mode}: https://localhost:{server.server_port}/healthz", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
