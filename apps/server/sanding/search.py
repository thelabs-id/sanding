"""Read-only web search providers for Sanding (CAP-01).

Supports two allowlisted providers in fallback order:
- searxng: Private self-hosted SearXNG JSON API (`GET <SANDING_SEARXNG_URL>/search?format=json`, primary free metasearch)
- jina:    Jina AI Search API (`POST https://s.jina.ai/`, `X-Respond-With: no-content`, fallback requiring `JINA_PAYG_API_KEY`)

External responses are untrusted input: redirects are refused, body size and shared wall-clock
deadlines are bounded, every container and field is validated and length-capped, and API keys are
never included in exceptions, audit logs, or non-Jina requests.
"""

import contextlib
import http.client
import json
import socket
import ssl
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

MAX_BODY_BYTES = 262_144  # 256 KiB cap on external JSON payloads
READ_CHUNK_BYTES = 8192
MAX_IN_FLIGHT_FETCHES = 8
USER_AGENT = "sanding/0.2 (+https://thelabs.id)"
PROVIDERS = ("searxng", "jina")
_SEARXNG_HTTP_HOSTS = frozenset({"searxng", "localhost", "127.0.0.1", "::1"})
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS_CAP = 5
_TLS_CONTEXT = ssl.create_default_context()
_FETCH_SLOTS = threading.BoundedSemaphore(MAX_IN_FLIGHT_FETCHES)


class SearchError(RuntimeError):
    """Raised when an external search provider fails, times out, or returns malformed data."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str

    def to_dict(self) -> dict[str, str]:
        return {"title": self.title, "url": self.url, "snippet": self.snippet}


@dataclass(frozen=True)
class SearchReport:
    provider: str
    query: str
    results: list[SearchResult]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "query": self.query,
            "result_count": len(self.results),
            "results": [r.to_dict() for r in self.results],
            "untrusted_external_data": True,
            "durable_memory": False,
        }


DispatchGuard = Callable[[float], contextlib.AbstractContextManager[bool]]
Fetcher = Callable[[str, bytes, float, dict[str, str]], bytes]


def _reject_non_finite_constant(token: str) -> Any:
    raise SearchError(f"non_finite_json:{token}")


def _loads_strict(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_non_finite_constant)
    except SearchError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        raise SearchError("malformed_json") from error
    if not isinstance(parsed, dict):
        raise SearchError("malformed_json_root")
    return parsed


def is_valid_api_key(api_key: str) -> bool:
    """Return True if api_key is a non-empty single-line header-safe token."""
    cleaned = api_key.strip()
    if not cleaned:
        return False
    return not any(ord(ch) <= 32 or ord(ch) >= 127 for ch in cleaned)


def is_valid_searxng_url(url: str) -> bool:
    """Return True if url is a safe SearXNG base URL (http only for private Compose/loopback hosts, or https)."""
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 200 or "?" in cleaned or "#" in cleaned:
        return False
    if any(ord(ch) <= 32 or ord(ch) >= 127 or unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in cleaned):
        return False
    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError:
        return False
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return False
    if parsed.query or parsed.fragment:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and parsed.hostname.lower() in _SEARXNG_HTTP_HOSTS


def has_configured_provider(allowed_providers: Sequence[str], *, api_key: str = "", searxng_url: str = "") -> bool:
    for provider in allowed_providers:
        if provider == "jina" and is_valid_api_key(api_key):
            return True
        if provider == "searxng" and is_valid_searxng_url(searxng_url):
            return True
    return False


def _clean_field(value: Any, max_len: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(
        "".join(
            ch if unicodedata.category(ch) not in ("Cc", "Cf", "Cs") else " "
            for ch in value
        ).split()
    )
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _clean_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or len(raw) > 500 or any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in raw):
        return ""
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return raw


def _request_with_deadline(
    conn: http.client.HTTPConnection,
    method: str,
    path: str,
    body: bytes | None,
    headers: dict[str, str],
    timeout: float,
    dispatch_guard: DispatchGuard | None = None,
) -> bytes:
    """Run a single HTTP(S) request under a hard wall-clock deadline (connect + headers + body).

    Redirects are never followed. When dispatch_guard is supplied, conn.connect() runs outside any
    DB transaction, the guard runs strictly around conn.request(...) and exits before getresponse().
    """
    if timeout <= 0:
        raise SearchError("deadline_exceeded")
    deadline = time.monotonic() + timeout
    if not _FETCH_SLOTS.acquire(timeout=min(timeout, 0.25)):
        raise SearchError("provider_overloaded")
    outcome: dict[str, Any] = {}
    cancel_event = threading.Event()
    resp_holder: dict[str, Any] = {"resp": None}
    sock_holder: dict[str, Any] = {"sock": None}

    def _abort_transport_socket() -> None:
        """Interrupt any blocked socket I/O without acquiring BufferedReader's lock via resp.close()."""
        resp = resp_holder["resp"]
        fp = getattr(resp, "fp", None) if resp is not None else None
        raw_fp = getattr(fp, "raw", None)
        candidates = (
            sock_holder["sock"],
            getattr(conn, "sock", None),
            getattr(raw_fp, "_sock", None),
        )
        seen: set[int] = set()
        for sock_candidate in candidates:
            if sock_candidate is None or id(sock_candidate) in seen:
                continue
            seen.add(id(sock_candidate))
            with contextlib.suppress(Exception):
                sock_candidate.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                sock_candidate.close()

    def _worker() -> None:
        try:
            rem_connect = deadline - time.monotonic()
            if rem_connect <= 0 or cancel_event.is_set():
                raise TimeoutError("deadline_exceeded")
            conn.timeout = rem_connect
            conn.connect()
            sock_holder["sock"] = getattr(conn, "sock", None)
            if cancel_event.is_set():
                raise TimeoutError("deadline_exceeded")

            rem_send = deadline - time.monotonic()
            if rem_send <= 0:
                raise TimeoutError("deadline_exceeded")
            if conn.sock is not None:
                with contextlib.suppress(OSError):
                    conn.sock.settimeout(rem_send)

            if dispatch_guard is not None:
                with dispatch_guard(rem_send) as allowed:
                    if not allowed:
                        raise SearchError("dispatch_revoked")
                    rem_write = deadline - time.monotonic()
                    if rem_write <= 0 or cancel_event.is_set():
                        raise TimeoutError("deadline_exceeded")
                    if conn.sock is not None:
                        with contextlib.suppress(OSError):
                            conn.sock.settimeout(rem_write)
                    conn.request(method, path, body=body, headers=headers)
            else:
                conn.request(method, path, body=body, headers=headers)

            rem_hdr = deadline - time.monotonic()
            if rem_hdr <= 0 or cancel_event.is_set():
                raise TimeoutError("deadline_exceeded")
            if conn.sock is not None:
                with contextlib.suppress(OSError):
                    conn.sock.settimeout(rem_hdr)

            resp = conn.getresponse()
            resp_holder["resp"] = resp
            if 300 <= resp.status < 400:
                raise SearchError("redirect_refused")
            if resp.status in (401, 403):
                raise SearchError("provider_auth_failed")
            if resp.status == 429:
                raise SearchError("provider_rate_limited")
            if resp.status != 200:
                raise SearchError("provider_http_error")

            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancel_event.is_set():
                    raise TimeoutError("deadline_exceeded")
                for sock_candidate in (
                    sock_holder["sock"],
                    conn.sock,
                    getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None),
                ):
                    if sock_candidate is not None:
                        with contextlib.suppress(OSError):
                            sock_candidate.settimeout(remaining)
                read_len = min(READ_CHUNK_BYTES, MAX_BODY_BYTES + 1 - total)
                if hasattr(resp, "read1"):
                    chunk = resp.read1(read_len)
                else:
                    chunk = resp.read(read_len)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    raise SearchError("response_too_large")
                chunks.append(chunk)
            outcome["data"] = b"".join(chunks)
        except Exception as error:
            outcome["error"] = error
        finally:
            resp = resp_holder["resp"]
            if resp is not None:
                with contextlib.suppress(Exception):
                    resp.close()
            with contextlib.suppress(Exception):
                conn.close()
            _FETCH_SLOTS.release()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()
    remaining_wait = max(0.0, deadline - time.monotonic())
    worker.join(timeout=remaining_wait)
    if worker.is_alive():
        cancel_event.set()
        _abort_transport_socket()
        raise SearchError("deadline_exceeded")
    if "error" in outcome:
        err = outcome["error"]
        if isinstance(err, SearchError):
            raise err
        if isinstance(err, TimeoutError):
            raise SearchError("deadline_exceeded") from None
        # Suppress raw transport exceptions so header values (e.g. Authorization) cannot leak via __cause__.
        raise SearchError("provider_unavailable") from None
    data = outcome.get("data")
    if not isinstance(data, bytes):
        raise SearchError("provider_unavailable")
    return data


def _post_with_deadline(
    conn: http.client.HTTPSConnection,
    path: str,
    body: bytes,
    headers: dict[str, str],
    timeout: float,
    dispatch_guard: DispatchGuard | None = None,
) -> bytes:
    return _request_with_deadline(conn, "POST", path, body, headers, timeout, dispatch_guard=dispatch_guard)


def _fetch_jina_direct(
    url: str,
    body: bytes,
    timeout: float,
    headers: dict[str, str],
    dispatch_guard: DispatchGuard | None = None,
) -> bytes:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "s.jina.ai":
        raise SearchError("provider_host_disallowed")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=timeout, context=_TLS_CONTEXT)
    return _request_with_deadline(conn, "POST", path, body, headers, timeout, dispatch_guard=dispatch_guard)


def _fetch_searxng_direct(
    url: str,
    timeout: float,
    headers: dict[str, str],
    dispatch_guard: DispatchGuard | None = None,
) -> bytes:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise SearchError("provider_host_disallowed") from None
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise SearchError("provider_host_disallowed")
    if not parsed.path.endswith("/search"):
        raise SearchError("provider_host_disallowed")
    path = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            parsed.hostname, port or 443, timeout=timeout, context=_TLS_CONTEXT,
        )
    elif parsed.scheme == "http" and parsed.hostname.lower() in _SEARXNG_HTTP_HOSTS:
        conn = http.client.HTTPConnection(parsed.hostname, port or 80, timeout=timeout)
    else:
        raise SearchError("provider_host_disallowed")
    return _request_with_deadline(conn, "GET", path, None, headers, timeout, dispatch_guard=dispatch_guard)


def default_fetch(url: str, body: bytes, timeout: float, headers: dict[str, str]) -> bytes:
    if body:
        return _fetch_jina_direct(url, body, timeout, headers)
    return _fetch_searxng_direct(url, timeout, headers)


_DEFAULT_FETCH = default_fetch


def _authorize_bounded(authorize_provider: Callable[[str, float], bool], provider: str, remaining: float) -> bool:
    if remaining <= 0:
        return False
    if not _FETCH_SLOTS.acquire(timeout=min(remaining, 0.25)):
        return False
    result: dict[str, bool] = {}

    def _run() -> None:
        try:
            result["ok"] = bool(authorize_provider(provider, remaining))
        except Exception:
            result["ok"] = False
        finally:
            _FETCH_SLOTS.release()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=remaining)
    if thread.is_alive():
        return False
    return result.get("ok", False)


def parse_jina_response(raw: bytes, *, query: str, max_results: int) -> SearchReport:
    payload = _loads_strict(raw)
    data = payload.get("data")
    if not isinstance(data, list):
        raise SearchError("malformed_jina_data")
    results: list[SearchResult] = []
    seen_urls: set[str] = set()
    limit = max(1, min(MAX_RESULTS_CAP, int(max_results)))
    for item in data:
        if len(results) >= limit:
            break
        if not isinstance(item, dict):
            continue
        url = _clean_url(item.get("url"))
        title = _clean_field(item.get("title"), 200)
        snippet = _clean_field(item.get("description") or item.get("content"), 400)
        if not url or not title or url in seen_urls:
            continue
        seen_urls.add(url)
        results.append(SearchResult(title=title, url=url, snippet=snippet))
    return SearchReport(provider="jina", query=query, results=results)


def parse_searxng_response(raw: bytes, *, query: str, max_results: int) -> SearchReport:
    payload = _loads_strict(raw)
    items = payload.get("results")
    if not isinstance(items, list):
        raise SearchError("malformed_searxng_data")
    results: list[SearchResult] = []
    seen_urls: set[str] = set()
    limit = max(1, min(MAX_RESULTS_CAP, int(max_results)))
    for item in items:
        if len(results) >= limit:
            break
        if not isinstance(item, dict):
            continue
        url = _clean_url(item.get("url"))
        title = _clean_field(item.get("title"), 200)
        snippet = _clean_field(item.get("content"), 400)
        if not url or not title or url in seen_urls:
            continue
        seen_urls.add(url)
        results.append(SearchResult(title=title, url=url, snippet=snippet))
    return SearchReport(provider="searxng", query=query, results=results)


def fetch_search(
    *,
    query: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    allowed_providers: tuple[str, ...] = PROVIDERS,
    api_key: str = "",
    searxng_url: str = "",
    timeout: float = 12.0,
    fetcher: Fetcher | None = None,
    authorize_provider: Callable[[str, float], bool] | None = None,
    dispatch_guard_for: Callable[[str], DispatchGuard] | None = None,
) -> SearchReport:
    """Run read-only web search using allowlisted providers in fallback order under a shared deadline."""
    actual_fetcher = default_fetch if fetcher is None else fetcher
    providers = [p for p in allowed_providers if p in PROVIDERS]
    if not providers:
        raise SearchError("no_allowed_providers")
    configured = [
        p for p in providers
        if (p == "jina" and is_valid_api_key(api_key))
        or (p == "searxng" and is_valid_searxng_url(searxng_url))
    ]
    if not configured:
        raise SearchError("provider_not_configured")
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    empty_fallback: SearchReport | None = None

    for idx, provider in enumerate(configured):
        has_more = idx + 1 < len(configured)
        has_fallback = has_more
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if empty_fallback is not None:
                return empty_fallback
            raise SearchError("deadline_exceeded")
        if authorize_provider is not None and not _authorize_bounded(authorize_provider, provider, remaining):
            raise SearchError("provider_revoked")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if empty_fallback is not None:
                return empty_fallback
            raise SearchError("deadline_exceeded")
        # Reserve half of the shared deadline for a configured fallback so a stalled primary cannot
        # consume the entire budget and prevent fallback execution.
        attempt_timeout = min(remaining, max(0.05, timeout * 0.5)) if has_fallback else remaining

        guard = dispatch_guard_for(provider) if dispatch_guard_for is not None else None
        if provider == "jina":
            if not is_valid_api_key(api_key):
                last_error = SearchError("provider_not_configured")
                continue
            url = "https://s.jina.ai/"
            body = json.dumps({"q": query}, ensure_ascii=False).encode("utf-8")
            headers = {
                "Authorization": f"Bearer {api_key.strip()}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Respond-With": "no-content",
                "User-Agent": USER_AGENT,
            }
            try:
                if actual_fetcher is _DEFAULT_FETCH and guard is not None:
                    raw = _fetch_jina_direct(url, body, attempt_timeout, headers, dispatch_guard=guard)
                else:
                    raw = actual_fetcher(url, body, attempt_timeout, headers)
                report = parse_jina_response(raw, query=query, max_results=max_results)
                if report.results or not has_more:
                    return report
                empty_fallback = report
                continue
            except SearchError as error:
                if str(error) in ("dispatch_revoked", "provider_revoked"):
                    raise
                if str(error) == "deadline_exceeded":
                    if has_fallback and (deadline - time.monotonic()) > 0:
                        last_error = error
                        continue
                    if empty_fallback is not None:
                        return empty_fallback
                    raise
                last_error = error
                continue
            except Exception:
                last_error = SearchError("provider_unavailable")
                continue

        if provider == "searxng":
            if not is_valid_searxng_url(searxng_url):
                last_error = SearchError("provider_not_configured")
                continue
            base = searxng_url.strip().rstrip("/")
            url = f"{base}/search?{urlencode({'q': query, 'format': 'json'})}"
            headers = {
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            }
            try:
                if actual_fetcher is _DEFAULT_FETCH and guard is not None:
                    raw = _fetch_searxng_direct(url, attempt_timeout, headers, dispatch_guard=guard)
                else:
                    raw = actual_fetcher(url, b"", attempt_timeout, headers)
                report = parse_searxng_response(raw, query=query, max_results=max_results)
                if report.results or not has_more:
                    return report
                # If SearXNG returned 0 hits (e.g. upstream engines throttled), try fallback provider.
                empty_fallback = report
                continue
            except SearchError as error:
                if str(error) in ("dispatch_revoked", "provider_revoked"):
                    raise
                if str(error) == "deadline_exceeded":
                    if has_fallback and (deadline - time.monotonic()) > 0:
                        last_error = error
                        continue
                    if empty_fallback is not None:
                        return empty_fallback
                    raise
                last_error = error
                continue
            except Exception:
                last_error = SearchError("provider_unavailable")
                continue

    if empty_fallback is not None:
        return empty_fallback
    if isinstance(last_error, SearchError):
        raise last_error
    raise SearchError("provider_unavailable") from None
