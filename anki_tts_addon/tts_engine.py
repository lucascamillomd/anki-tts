"""
TTS engine for the Anki TTS add-on.
Fallback: Edge TTS (online/cached) -> system TTS.
Edge TTS is bundled in vendor/ and imported directly.
"""

import asyncio
import concurrent.futures
import errno
import os
import ssl
import sys
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import logging
import platform
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Callable

from .audio_cache import (
    AudioCache, AudioTooSmallError, generated_audio_size, speech_cache_key,
)

log = logging.getLogger(__name__)

# Status callback — set by __init__.py to show tooltips to the user
_status_callback: Optional[Callable[[str], None]] = None
# Called (from an engine thread) when Edge works again after the breaker
# tripped, so failed clips can be retried without waiting for a restart.
# Receives the outage: its start (wall-clock seconds, the first failure of
# the streak that tripped the breaker) and how long it lasted in seconds.
_recovered_callback: Optional[Callable[[float, float], None]] = None
_edge_import_error: Optional[Exception] = None

# Older edge-tts sends a Sec-MS-GEC token Microsoft rejects with HTTP 403.
# Keep in sync with EDGE_TTS_MIN_VERSION in build_addon.sh.
EDGE_TTS_MIN_VERSION = (7, 3, 1)

# Live failures worth one immediate retry: Edge hiccups, not outages.
_TRANSIENT_HTTP_STATUSES = (429, 500, 502, 503, 504)
_TRANSIENT_ERROR_NAMES = (
    "ServerDisconnectedError",
    "ClientOSError",
    "NoAudioReceived",
)

# asyncio.TimeoutError and concurrent.futures.TimeoutError are only aliases of
# the builtin TimeoutError from Python 3.11; Anki still ships older Pythons.
_TIMEOUT_ERRORS = (
    TimeoutError,
    asyncio.TimeoutError,
    concurrent.futures.TimeoutError,
)

_NETWORK_ERRNOS = {
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTDOWN,
    errno.EHOSTUNREACH,
}


class _SpeechCancelled(Exception):
    pass


class _ClipWaitTimeout(Exception):
    """Another request still owns the clip. Edge itself hasn't failed."""


@dataclass(frozen=True)
class _EdgeRequest:
    """One live deadline across attempts, or a background cancellation event."""

    generation_id: Optional[int] = None
    deadline: Optional[float] = None
    prefetch_cancel: Optional[threading.Event] = None


class _ProcessStartError(Exception):
    """The player or system speech process failed before playing any audio."""


def set_status_callback(cb: Optional[Callable[[str], None]]):
    global _status_callback
    _status_callback = cb


def set_recovered_callback(cb: Optional[Callable[[float, float], None]]):
    global _recovered_callback
    _recovered_callback = cb


def _notify(msg: str):
    log.info(msg)
    callback = _status_callback
    if callback:
        try:
            callback(msg)
        except Exception:
            log.debug("TTS status callback failed", exc_info=True)


def _exception_chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _is_tls_error(exc: BaseException) -> bool:
    # Match on types, not text: every aiohttp connector error message embeds
    # "ssl:<context>", so a plain DNS failure would read as a TLS problem.
    return any(
        isinstance(e, ssl.SSLError)
        or type(e).__name__ in ("ClientSSLError", "ClientConnectorCertificateError")
        for e in _exception_chain(exc)
    )


def _is_network_error(exc: BaseException) -> bool:
    """True for connectivity failures (offline, DNS, refused), not TLS."""
    if _is_tls_error(exc):
        return False
    return any(
        isinstance(e, (socket.gaierror, ConnectionError))
        or (isinstance(e, OSError) and e.errno in _NETWORK_ERRNOS)
        for e in _exception_chain(exc)
    )


def _http_status(exc: BaseException) -> Optional[int]:
    """HTTP status of an aiohttp response/handshake error in the chain."""
    for e in _exception_chain(exc):
        status = getattr(e, "status", None)
        if isinstance(status, int) and not isinstance(status, bool):
            return status
    return None


def _is_transient_edge_error(exc: BaseException) -> bool:
    """True for failures one immediate retry may fix (not outages).

    403 is excluded (edge-tts already retried it after correcting its
    clock), and so are offline, TLS and missing-module errors.
    """
    if isinstance(exc, ModuleNotFoundError) or _is_tls_error(exc):
        return False
    status = _http_status(exc)
    if status is not None:
        return status in _TRANSIENT_HTTP_STATUSES
    chain = list(_exception_chain(exc))
    if any(
        isinstance(e, socket.gaierror)
        or (isinstance(e, OSError) and e.errno in _NETWORK_ERRNOS)
        for e in chain
    ):
        return False
    return any(
        isinstance(e, _TIMEOUT_ERRORS + (ConnectionResetError,))
        or type(e).__name__ in _TRANSIENT_ERROR_NAMES
        for e in chain
    )


def _edge_error_reason(exc: Exception) -> str:
    """Return a short user-facing reason for Edge TTS failure."""
    if isinstance(exc, ModuleNotFoundError):
        missing = exc.name or "dependency"
        return f"missing module: {missing}"
    if isinstance(exc, _TIMEOUT_ERRORS):
        return "request timed out"
    # Before the generic branch: the handshake message embeds the request
    # URL with its client token, which must not reach the log or tooltip.
    status = _http_status(exc)
    if status == 403:
        return (
            "Edge rejected the request (HTTP 403; "
            "bundled edge-tts may be outdated)"
        )
    if status is not None:
        return f"Edge service error (HTTP {status})"

    if _is_tls_error(exc):
        return "TLS/certificate error"
    if _is_network_error(exc):
        return "network connection failed"

    msg = str(exc).strip()
    low = msg.lower()
    if "certificate verify failed" in low:
        return "TLS/certificate error"
    if (
        "cannot connect" in low
        or "name or service not known" in low
        or "nodename nor servname" in low
        or "temporary failure in name resolution" in low
        or "network is unreachable" in low
        or "connection reset" in low
        or "connection refused" in low
    ):
        return "network connection failed"
    if msg:
        return msg.splitlines()[0][:120]
    return exc.__class__.__name__


def _notify_edge_unavailable(exc: Exception):
    _notify(
        f"Edge TTS unavailable ({_edge_error_reason(exc)}) — using system voice"
    )


def _addon_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def _vendor_dir() -> str:
    d = os.path.join(_addon_dir(), "vendor")
    os.makedirs(d, exist_ok=True)
    return d


def _ensure_vendor_on_path():
    vd = _vendor_dir()
    if vd not in sys.path:
        sys.path.insert(0, vd)


# ---------------------------------------------------------------------------
# Edge TTS (online, best quality)
# ---------------------------------------------------------------------------

def _import_edge_tts():
    """Import bundled edge_tts from vendor/ (no runtime installs)."""
    global _edge_import_error
    _ensure_vendor_on_path()
    try:
        import edge_tts
    except Exception as e:
        _edge_import_error = e
        log.warning("edge_tts import failed: %s", e)
        return None
    _edge_import_error = None
    version = getattr(edge_tts, "__version__", "?")
    log.info("edge_tts %s loaded", version)
    try:
        version_info = tuple(getattr(edge_tts, "__version_info__", ()))
    except TypeError:
        version_info = ()
    if version_info and version_info < EDGE_TTS_MIN_VERSION:
        log.warning(
            "Bundled edge-tts %s is older than %s; Microsoft may reject it "
            "(HTTP 403). Rebuild the add-on with REFRESH_VENDOR=1.",
            version,
            ".".join(str(p) for p in EDGE_TTS_MIN_VERSION),
        )
    return edge_tts


def bundled_edge_tts_version() -> Optional[str]:
    """Version of the bundled edge_tts, read from its file without importing."""
    path = Path(_addon_dir(), "vendor", "edge_tts", "version.py")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    match = re.search(r"^__version__\s*=\s*[\"']([^\"']+)[\"']", text, re.M)
    return match.group(1) if match else None


class EdgeCircuitBreaker:
    """Stops hammering Edge after repeated failures, then retries later.

    Trips after THRESHOLD consecutive generation failures. Background
    prefetch pauses for an escalating cooldown. Live speech skips Edge for
    LIVE_COOLDOWN_SECONDS only after a timeout trip: fast failures (403,
    offline) cost a live card under two seconds, and skipping would miss
    Edge coming back. After a cooldown one more failure re-trips it, and
    any success closes it again.
    """

    THRESHOLD = 3
    LIVE_COOLDOWN_SECONDS = 60
    PREFETCH_COOLDOWNS_SECONDS = (60, 300, 900)

    def __init__(self, clock=time.monotonic, wall_clock=time.time):
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._failures = 0
        self._trips = 0
        # Wall-clock time of the first failure of the current streak.
        self._streak_started_at = None
        self._tripped_at = None
        self._open_until = 0.0
        self._last_error = None
        self._last_trip_slow = False

    def record_success(self) -> Optional[tuple]:
        """Reset the breaker.

        Returns (outage_started_at, outage_seconds) when this closed a
        breaker that had tripped, else None. The outage starts at the first
        failure of the streak that tripped it (wall-clock seconds).
        """
        with self._lock:
            recovered = None
            if self._trips > 0 and self._streak_started_at is not None:
                started = self._streak_started_at
                recovered = (started, max(0.0, self._wall_clock() - started))
            self._failures = 0
            self._trips = 0
            self._streak_started_at = None
            self._tripped_at = None
            self._open_until = 0.0
            self._last_trip_slow = False
            return recovered

    def record_failure(self, error) -> bool:
        """Count a failure; return True when this failure trips the breaker."""
        with self._lock:
            now = self._clock()
            self._last_error = _edge_error_reason(error)
            if self._failures == 0 and self._trips == 0:
                self._streak_started_at = self._wall_clock()
            self._failures += 1
            threshold = 1 if self._trips else self.THRESHOLD
            if self._failures < threshold or now < self._open_until:
                return False
            cooldowns = self.PREFETCH_COOLDOWNS_SECONDS
            cooldown = cooldowns[min(self._trips, len(cooldowns) - 1)]
            self._trips += 1
            self._failures = 0
            self._tripped_at = now
            self._open_until = now + cooldown
            self._last_trip_slow = isinstance(error, _TIMEOUT_ERRORS)
            return True

    def live_retry_in(self) -> float:
        with self._lock:
            if self._tripped_at is None or not self._last_trip_slow:
                return 0.0
            until = min(
                self._open_until,
                self._tripped_at + self.LIVE_COOLDOWN_SECONDS,
            )
            return max(0.0, until - self._clock())

    def prefetch_retry_in(self) -> float:
        with self._lock:
            return max(0.0, self._open_until - self._clock())

    def snapshot(self) -> dict:
        with self._lock:
            retry_in = max(0.0, self._open_until - self._clock())
            return {
                "open": retry_in > 0,
                "retry_in": retry_in,
                "consecutive_failures": self._failures,
                "trips": self._trips,
                "last_error": self._last_error,
            }


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class TTSEngine:
    """Manages TTS with fallback: Edge TTS -> system voice."""

    EDGE_VOICE = "en-GB-RyanNeural"
    # Background requests may take their time; a live card past ~10 s is one
    # the user has usually moved on from, so it falls back sooner.
    EDGE_REQUEST_TIMEOUT_SECONDS = 30
    EDGE_LIVE_TIMEOUT_SECONDS = 10
    # A transient live failure is retried once if it failed this fast.
    LIVE_RETRY_WINDOW_SECONDS = 4.0
    PROCESS_TIMEOUT_SECONDS = 120
    STOP_WAIT_SECONDS = 0.2
    GENERATION_LOCK_POLL_SECONDS = 0.1
    EDGE_MISSING_PAUSE_SECONDS = 3600.0
    # Evict down to this fraction of the limit so a full cache is not
    # rescanned after every new clip.
    CLEANUP_TARGET_RATIO = 0.9

    def __init__(
        self,
        audio_cache: Optional[AudioCache] = None,
        cache_max_bytes: Optional[int] = None,
    ):
        self._process: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._lazy_lock = threading.Lock()
        self._generation_lock = threading.Lock()
        self._generation_id = 0
        self._audio_cache = audio_cache
        self._cache_max_bytes = cache_max_bytes
        self._edge_tts = None
        self._edge_tts_checked = False
        self._edge_tts_version = None
        self._breaker = EdgeCircuitBreaker()
        self._rejected_notified = False
        self._shutdown = False
        # All Edge requests run on one long-lived asyncio loop, so in-flight
        # requests can be cancelled and no thread is created per request.
        self._loop = None
        self._loop_thread = None
        self._loop_lock = threading.Lock()
        self._futures_lock = threading.Lock()
        self._prefetch_futures = set()
        self._prefetch_cancel = threading.Event()
        self._live_futures = {}
        self._local = threading.local()
        # One speech worker consumes a single-slot mailbox: the latest
        # speak() request replaces any request that has not started yet.
        self._speech_cond = threading.Condition()
        self._speech_request = None
        self._speech_thread = None
        self._stats_lock = threading.Lock()
        self._live_hits = 0
        self._live_misses = 0
        # Live cards Edge did not speak, by reason (this session).
        self._live_fallbacks = {}

    def set_cache_max_bytes(self, cache_max_bytes: Optional[int]) -> None:
        self._cache_max_bytes = cache_max_bytes

    def set_audio_cache(self, audio_cache: Optional[AudioCache]) -> None:
        """Swap the cache wiring in place (used when a clean rebuild can't run)."""
        self._audio_cache = audio_cache

    def _get_edge_tts(self):
        """Lazily load bundled edge_tts on first call."""
        with self._lazy_lock:
            if not self._edge_tts_checked:
                self._edge_tts = _import_edge_tts()
                self._edge_tts_checked = True
                if self._edge_tts is not None:
                    self._edge_tts_version = getattr(
                        self._edge_tts, "__version__", None
                    )
                if self._edge_tts is None:
                    _notify_edge_unavailable(
                        _edge_import_error
                        or RuntimeError("edge_tts import failed")
                    )
            return self._edge_tts

    # -- status -------------------------------------------------------------

    def _edge_missing_reason(self) -> Optional[str]:
        """Why bundled edge_tts could not be imported (None when fine/unchecked)."""
        # The monitor runs on the UI thread. The import publishes the module
        # before setting checked, so an in-progress load is still unchecked.
        if not self._edge_tts_checked or self._edge_tts is not None:
            return None
        return "Edge TTS not installed: " + _edge_error_reason(
            _edge_import_error or RuntimeError("edge_tts import failed")
        )

    def edge_status(self) -> dict:
        status = self._breaker.snapshot()
        status["version"] = self._edge_tts_version
        missing = self._edge_missing_reason()
        if missing is not None:
            # A missing module is not a transient outage: report it as down
            # (the breaker never sees it) so the monitor doesn't say "OK".
            status.update(
                open=True, retry_in=0.0, last_error=missing, missing=True
            )
        return status

    def live_stats(self) -> dict:
        with self._stats_lock:
            return {
                "hits": self._live_hits,
                "misses": self._live_misses,
                "fallbacks": dict(self._live_fallbacks),
            }

    def status_snapshot(self) -> dict:
        with self._speech_cond:
            speaking = self._speech_thread is not None
        return {
            "edge": self.edge_status(),
            "live": self.live_stats(),
            "speaking": speaking,
        }

    def prefetch_pause_seconds(self) -> float:
        """Seconds background prefetch should wait before using Edge again."""
        if self._edge_missing_reason() is not None:
            # edge_tts can't appear without restarting Anki: hold the queue
            # instead of failing (and backing off) every remaining card.
            return self.EDGE_MISSING_PAUSE_SECONDS
        return self._breaker.prefetch_retry_in()

    def _count_live(self, hit: bool) -> None:
        with self._stats_lock:
            if hit:
                self._live_hits += 1
            else:
                self._live_misses += 1

    def _count_fallback(self, reason: str) -> None:
        with self._stats_lock:
            self._live_fallbacks[reason] = (
                self._live_fallbacks.get(reason, 0) + 1
            )

    # -- live speech --------------------------------------------------------

    def speak(self, text: str, config: dict) -> None:
        """Stop any current speech, then speak text on the speech worker."""
        self.stop()
        generation_id = self._begin_generation()
        speed = (config or {}).get("speed", 1.5)
        self._cancel_live_requests_except(
            self._cache_key(text, speed) if text else None
        )
        with self._speech_cond:
            if self._shutdown:
                return
            self._speech_request = (text, dict(config or {}), generation_id)
            if self._speech_thread is None:
                self._speech_thread = threading.Thread(
                    target=self._speech_worker,
                    daemon=True,
                    name="anki-tts-speech",
                )
                self._speech_thread.start()
            self._speech_cond.notify_all()

    def _speech_worker(self) -> None:
        while True:
            with self._speech_cond:
                request = self._speech_request
                self._speech_request = None
                if request is None or self._shutdown:
                    self._speech_thread = None
                    self._speech_cond.notify_all()
                    return
            text, config, generation_id = request
            try:
                self._speak(text, config, generation_id)
            except _SpeechCancelled:
                pass
            except Exception:
                log.warning("TTS speech failed", exc_info=True)

    def wait_for_speech(self, timeout: Optional[float] = None) -> bool:
        """Wait for the live speech worker to finish."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._speech_cond:
            while (
                self._speech_thread is not None
                and self._speech_thread is not threading.current_thread()
            ):
                if not self._speech_thread.is_alive():
                    self._speech_thread = None
                    break
                if deadline is None:
                    self._speech_cond.wait(0.1)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._speech_cond.wait(min(remaining, 0.1))
            return True

    def _begin_generation(self) -> int:
        with self._generation_lock:
            return self._generation_id

    def _cancel_generation(self) -> None:
        with self._generation_lock:
            self._generation_id += 1

    def _is_generation_current(self, generation_id: Optional[int]) -> bool:
        if generation_id is None:
            return True
        with self._generation_lock:
            return generation_id == self._generation_id

    def _raise_if_cancelled(self, generation_id: Optional[int]) -> None:
        if not self._is_generation_current(generation_id):
            raise _SpeechCancelled()

    def _check_request(self, request: _EdgeRequest) -> None:
        if self._shutdown or (
            request.prefetch_cancel is not None and request.prefetch_cancel.is_set()
        ):
            raise _SpeechCancelled()
        self._raise_if_cancelled(request.generation_id)

    def _is_generation_current_locked(
        self, generation_id: Optional[int]
    ) -> bool:
        return generation_id is None or generation_id == self._generation_id

    def _register_process_if_current(
        self, generation_id: Optional[int], cmd: list, *, pipe_stdin: bool
    ):
        with self._generation_lock:
            if not self._is_generation_current_locked(generation_id):
                raise _SpeechCancelled()
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE if pipe_stdin else None
                )
            except OSError as exc:
                raise _ProcessStartError(f"Could not start {cmd[0]}: {exc}") from exc
            with self._lock:
                self._process = proc
            return proc

    # -- prefetch -----------------------------------------------------------

    def prefetch(self, text: str, config: dict) -> Optional[bool]:
        """Generate Edge audio into the cache without playing it.

        Returns True when cached, False on failure, None when cancelled or
        while Edge is paused by the circuit breaker (not a card failure).
        """
        self._local.prefetch_error = None
        request = _EdgeRequest(prefetch_cancel=self._prefetch_cancel)
        if not text or self._audio_cache is None:
            self._local.prefetch_error = "audio cache disabled"
            return False

        speed = config.get("speed", 1.5)
        if self._cached_path(text, speed) is not None:
            return True

        if self._breaker.prefetch_retry_in() > 0:
            return None

        edge_tts = self._get_edge_tts()
        if edge_tts is None:
            # Not this card's fault: leave it unfailed; the worker pauses on
            # prefetch_pause_seconds() and the monitor shows the reason.
            return None

        try:
            # Prefetch is intentionally decoupled from the live playback
            # generation: a card advance during review (speak()->stop()) must
            # not cancel or delete in-flight warm-up work.
            self._generate_edge_cached(text, speed, edge_tts, request)
        except _SpeechCancelled:
            return None
        except AudioTooSmallError as e:
            log.warning("Edge TTS prefetch produced unusable audio: %s", e)
            self._local.prefetch_error = f"audio too small: {e}"
            return False
        except _TIMEOUT_ERRORS as e:
            self._record_edge_failure(e)
            log.warning(
                "Edge TTS prefetch timed out: %s", str(e) or type(e).__name__
            )
            self._local.prefetch_error = "request timed out"
            return False
        except Exception as e:
            # A transient Edge error must not disable the remaining cache queue.
            # Let the worker record the real error for this card and continue.
            self._record_edge_failure(e)
            reason = _edge_error_reason(e)
            if _http_status(e) is not None:
                # Rejected by Microsoft (403, 429, 5xx): one line, no
                # traceback (the reason says it all, and the raw handshake
                # message carries the client token).
                log.warning("Edge TTS prefetch failed: %s", reason)
                self._local.prefetch_error = reason
                return False
            if not _is_network_error(e):
                log.warning("Edge TTS prefetch failed: %s", reason)
                raise
            # Being offline is expected: one line, no traceback. The breaker
            # still pauses the queue until the network is back.
            log.warning("Edge TTS prefetch failed: %s (%s)", reason, e)
            self._local.prefetch_error = reason
            return False
        else:
            self._record_edge_success()
            self._cleanup_cache()
            return True

    def last_prefetch_error(self) -> Optional[str]:
        """Reason for this thread's last failed prefetch() (None if none)."""
        return getattr(self._local, "prefetch_error", None)

    def cancel_prefetch(self) -> None:
        """Cancel in-flight background Edge requests (used on stop/close)."""
        with self._futures_lock:
            # Include workers waiting for a clip or the first import, before
            # they have a future. A subsequent restart gets a fresh event.
            self._prefetch_cancel.set()
            self._prefetch_cancel = threading.Event()
            futures = list(self._prefetch_futures)
        for future in futures:
            future.cancel()

    def shutdown(self, timeout: float = 0.2) -> bool:
        """Stop speech, cancel all Edge requests and stop the asyncio loop.

        Waits at most ``timeout`` seconds; returns True when the loop thread
        has exited. The engine refuses new speech afterwards.
        """
        with self._speech_cond:
            self._shutdown = True
            self._speech_request = None
            self._speech_cond.notify_all()
        self.stop()
        with self._futures_lock:
            futures = list(self._prefetch_futures)
            futures.extend(self._live_futures)
        for future in futures:
            future.cancel()
        with self._loop_lock:
            loop, thread = self._loop, self._loop_thread
            self._loop = None
            self._loop_thread = None
        if loop is not None:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if thread is not None:
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True

    # -- speech pipeline ----------------------------------------------------

    def _speak(
        self, text: str, config: dict, generation_id: Optional[int] = None
    ) -> None:
        speed = config.get("speed", 1.5)
        try:
            if self._speak_edge(text, speed, generation_id):
                return
        except _ProcessStartError as exc:
            log.warning("TTS player unavailable: %s", exc)
            self._count_fallback("audio player unavailable")

        if config.get("fallback_to_system", True):
            self._speak_system(text, speed, generation_id)

    def _speak_edge(
        self, text: str, speed: float, generation_id: Optional[int]
    ) -> bool:
        self._raise_if_cancelled(generation_id)

        cached = self._cached_path(text, speed)
        self._count_live(hit=cached is not None)
        if cached is not None:
            try:
                self._play_cached_file(cached, generation_id)
                return True
            except (_SpeechCancelled, _ProcessStartError):
                raise
            except Exception as e:
                log.warning("Cached TTS playback failed, regenerating: %s", e)

        # Tier 1: Edge TTS (online, best quality), unless the breaker is open
        # after repeated timeouts.
        edge_tts = None
        retry_in = self._breaker.live_retry_in()
        if retry_in > 0:
            log.info(
                "Edge TTS paused (%s, %.0f s left); using system voice",
                self._breaker.snapshot()["last_error"],
                retry_in,
            )
            self._count_fallback("paused after timeouts")
        else:
            edge_tts = self._get_edge_tts()
            if edge_tts is None:
                self._count_fallback("edge_tts not installed")
        if edge_tts is not None:
            started = time.monotonic()
            request = _EdgeRequest(generation_id, started + self.EDGE_LIVE_TIMEOUT_SECONDS)
            for attempt in range(2):
                generated = None
                uncached = None
                try:
                    if self._audio_cache is None:
                        uncached = self._generate_edge_uncached(
                            text, speed, edge_tts, request
                        )
                    else:
                        generated = self._generate_edge_cached(
                            text, speed, edge_tts, request
                        )
                except _SpeechCancelled:
                    raise
                except _ClipWaitTimeout:
                    self._raise_if_cancelled(generation_id)
                    self._count_fallback("waiting for cached audio")
                    break
                except AudioTooSmallError as e:
                    # Content-level glitch, not Edge being down: fall back
                    # for this card but keep using Edge for the session.
                    self._raise_if_cancelled(generation_id)
                    log.warning(
                        "Edge TTS produced unusable audio, using system "
                        "voice for this card: %s",
                        e,
                    )
                    self._count_fallback("audio too small")
                    break
                except Exception as e:
                    self._raise_if_cancelled(generation_id)
                    reason = _edge_error_reason(e)
                    if (
                        attempt == 0
                        and time.monotonic() - started < min(
                            self.LIVE_RETRY_WINDOW_SECONDS, self.EDGE_LIVE_TIMEOUT_SECONDS
                        )
                        and _is_transient_edge_error(e)
                    ):
                        log.info("Edge TTS failed (%s); retrying once", reason)
                        continue
                    log.warning(
                        "Edge TTS failed, using system voice for this card: %s",
                        reason,
                    )
                    self._record_edge_failure(e)
                    self._count_fallback(reason)
                    break
                else:
                    self._record_edge_success()
                    # Playback errors are not Edge failures and must not make
                    # the same text be spoken a second time by the fallback.
                    # Evict only after playing: a cleanup can stat and delete
                    # thousands of clips, and the user is waiting to hear one.
                    try:
                        self._play_generated(generated, uncached, generation_id)
                    finally:
                        if generated is not None:
                            self._cleanup_cache()
                    return True
        return False

    def _play_generated(self, cached, uncached, generation_id) -> None:
        try:
            self._raise_if_cancelled(generation_id)
            if uncached is not None:
                self._play_file(str(uncached), generation_id)
            elif cached is not None:
                self._play_cached_file(cached, generation_id)
        except (_SpeechCancelled, _ProcessStartError):
            raise
        except Exception as e:
            log.warning("TTS playback failed: %s", e)
        finally:
            if uncached is not None:
                try:
                    os.unlink(uncached)
                except OSError:
                    pass

    def _record_edge_success(self) -> None:
        outage = self._breaker.record_success()
        if outage is None:
            return
        started_at, duration = outage
        log.info("Edge TTS recovered after %.0f s", duration)
        callback = _recovered_callback
        if callback:
            try:
                callback(started_at, duration)
            except Exception:
                log.debug("TTS recovered callback failed", exc_info=True)

    def _record_edge_failure(self, error: Exception) -> None:
        if self._breaker.record_failure(error):
            snapshot = self._breaker.snapshot()
            log.warning(
                "Edge TTS failing repeatedly (%s); pausing it for %.0f s",
                _edge_error_reason(error),
                snapshot["retry_in"],
            )
            if _http_status(error) != 403:
                _notify_edge_unavailable(error)
            elif not self._rejected_notified:
                # Retrying won't fix a rejected client: say what will, once.
                self._rejected_notified = True
                _notify(
                    "Edge TTS rejected by Microsoft (HTTP 403). Update the "
                    "Anki TTS add-on — using system voice"
                )

    def _cache_key(self, text: str, speed: float) -> str:
        return speech_cache_key(text, self.EDGE_VOICE, speed)

    def _cleanup_cache(self) -> None:
        """Evict old clips, but only when the tracked size is over the limit."""
        cache = self._audio_cache
        max_bytes = self._cache_max_bytes
        if cache is None or max_bytes is None:
            return
        try:
            cleanup_if_needed = getattr(cache, "cleanup_if_needed", None)
            if cleanup_if_needed is None:
                cache.cleanup(max_bytes)
            else:
                cleanup_if_needed(
                    max_bytes, int(max_bytes * self.CLEANUP_TARGET_RATIO)
                )
        except Exception as e:
            log.warning("Audio cache cleanup failed: %s", e)

    def _cached_path(self, text: str, speed: float) -> Optional[Path]:
        if self._audio_cache is None:
            return None
        return self._audio_cache.get(self._cache_key(text, speed))

    def _generate_edge_cached(
        self,
        text: str,
        speed: float,
        edge_tts,
        request: _EdgeRequest,
    ) -> Optional[Path]:
        cache = self._audio_cache
        if cache is None:
            return None

        # Both callers checked the cache just before; re-check under the lock.
        key = self._cache_key(text, speed)
        lock = cache.generation_lock(key)
        # Another thread may be generating this clip (the prefetch worker on
        # the card on screen): live speech must stay cancellable meanwhile.
        while True:
            self._check_request(request)
            wait = self.GENERATION_LOCK_POLL_SECONDS
            if request.deadline is not None:
                wait = min(wait, request.deadline - time.monotonic())
                if wait <= 0:
                    raise _ClipWaitTimeout()
            if lock.acquire(timeout=wait):
                break
        try:
            self._check_request(request)
            cached = cache.get(key)
            if cached is not None:
                return cached

            tmp = cache.temp_path_for_key(key)
            try:
                self._save_edge_audio(text, speed, edge_tts, tmp, request)
                # Always publish a finished clip, even if the card was
                # advanced meanwhile: it is valid and will be reused. Only
                # playback checks the generation.
                return cache.store_from_temp(key, tmp)
            except Exception:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
        finally:
            lock.release()

    def _generate_edge_uncached(
        self,
        text: str,
        speed: float,
        edge_tts,
        request: _EdgeRequest,
    ) -> Path:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            tmp = Path(f.name)
        try:
            self._check_request(request)
            self._save_edge_audio(text, speed, edge_tts, tmp, request)
            generated_audio_size(tmp)
            return tmp
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    def _play_cached_file(
        self, path: Path, generation_id: Optional[int] = None
    ) -> None:
        # Copy to a private temp file so a concurrent cache cleanup/clear can't
        # delete the file mid-playback; stream the copy rather than loading the
        # whole clip into memory.
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                tmp = Path(f.name)
            shutil.copyfile(path, tmp)
            self._play_file(str(tmp), generation_id)
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # -- Edge requests on the persistent loop -------------------------------

    def _ensure_loop(self):
        with self._loop_lock:
            if self._shutdown:
                raise _SpeechCancelled()
            if (
                self._loop is None
                or self._loop_thread is None
                or not self._loop_thread.is_alive()
            ):
                loop = asyncio.new_event_loop()
                thread = threading.Thread(
                    target=self._run_loop,
                    args=(loop,),
                    daemon=True,
                    name="anki-tts-edge-loop",
                )
                thread.start()
                self._loop = loop
                self._loop_thread = thread
            return self._loop

    @staticmethod
    def _run_loop(loop) -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.wait(pending, timeout=1))
            except Exception:
                log.debug("Edge TTS loop shutdown failed", exc_info=True)
            finally:
                loop.close()

    def _cancel_live_requests_except(self, key: Optional[str]) -> None:
        """Cancel live Edge requests for other text (the card moved on)."""
        with self._futures_lock:
            stale = [
                future for future, future_key in self._live_futures.items()
                if future_key != key
            ]
        for future in stale:
            future.cancel()

    def _save_edge_audio(
        self, text: str, speed: float, edge_tts, path, request: _EdgeRequest
    ) -> None:
        """Generate Edge TTS audio at path on the engine's asyncio loop."""
        rate_pct = int((speed - 1.0) * 100)
        rate_str = f"+{rate_pct}%" if rate_pct >= 0 else f"{rate_pct}%"
        tmp_path = os.fspath(path)

        async def _generate():
            try:
                comm = edge_tts.Communicate(text, self.EDGE_VOICE, rate=rate_str)
                await asyncio.wait_for(comm.save(tmp_path), timeout=timeout)
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

        loop = self._ensure_loop()
        with self._futures_lock:
            # A stop or a new card can arrive while the loop is starting.
            # Submit and register atomically with respect to cancellation.
            self._check_request(request)
            timeout = self.EDGE_REQUEST_TIMEOUT_SECONDS
            if request.deadline is not None:
                timeout = request.deadline - time.monotonic()
                if timeout <= 0:
                    raise _ClipWaitTimeout()
            future = asyncio.run_coroutine_threadsafe(_generate(), loop)
            if request.prefetch_cancel is not None:
                self._prefetch_futures.add(future)
            else:
                self._live_futures[future] = self._cache_key(text, speed)
        try:
            future.result(timeout=timeout if request.deadline is not None else timeout + 5)
        except concurrent.futures.CancelledError:
            raise _SpeechCancelled()
        except _TIMEOUT_ERRORS:
            if not future.done():
                future.cancel()
            raise
        finally:
            with self._futures_lock:
                self._prefetch_futures.discard(future)
                self._live_futures.pop(future, None)

    # -- processes ----------------------------------------------------------

    def _speak_system(
        self, text: str, speed: float, generation_id: Optional[int] = None
    ) -> None:
        """Use the OS built-in TTS as a last resort."""
        system = platform.system()
        input_bytes = None

        if system == "Darwin":
            rate = str(int(200 * speed))
            cmd = ["say", "-r", rate, text]
        elif system == "Linux":
            rate = str(int(175 * speed))
            cmd = ["espeak", "-s", rate, text]
        elif system == "Windows":
            sapi_rate = int((speed - 1.0) * 5)
            ps = (
                "[Console]::InputEncoding = [System.Text.Encoding]::UTF8;"
                "Add-Type -AssemblyName System.Speech;"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                f"$s.Rate = {sapi_rate};"
                "$s.Speak([Console]::In.ReadToEnd());"
            )
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps]
            input_bytes = text.encode("utf-8")
        else:
            return

        try:
            self._run_process(cmd, generation_id, input_bytes=input_bytes)
        except _ProcessStartError as exc:
            log.warning("System TTS unavailable: %s", exc)

    def _play_file(
        self, path: str, generation_id: Optional[int] = None
    ) -> None:
        """Play an audio file using platform-appropriate command."""
        system = platform.system()

        if system == "Darwin":
            cmd = ["afplay", path]
        elif system == "Linux":
            cmd = ["mpv", "--no-terminal", "--", path]
        elif system == "Windows":
            cmd = [
                "ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", path,
            ]
        else:
            return

        self._run_process(cmd, generation_id)

    def _run_process(
        self, cmd: list, generation_id: Optional[int] = None, *,
        input_bytes: Optional[bytes] = None,
    ) -> None:
        """Spawn a subprocess, wait for it, and clean up safely."""
        proc = self._register_process_if_current(
            generation_id, cmd, pipe_stdin=input_bytes is not None
        )
        try:
            if input_bytes is None:
                proc.wait(timeout=self.PROCESS_TIMEOUT_SECONDS)
            else:
                proc.communicate(input=input_bytes, timeout=self.PROCESS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            log.warning("TTS audio process timed out; stopping it")
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass
        finally:
            with self._lock:
                if self._process is proc:
                    self._process = None

    def stop(self) -> None:
        """Stop any in-progress speech without blocking the caller for long."""
        self._cancel_generation()
        with self._lock:
            proc = self._process

        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=self.STOP_WAIT_SECONDS)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

            with self._lock:
                if self._process is proc:
                    self._process = None
