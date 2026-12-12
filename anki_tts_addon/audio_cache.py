import hashlib
import json
import os
import stat
import threading
import time
import uuid
import weakref
from pathlib import Path


CACHE_FORMAT_VERSION = "edge-mp3-v1"
MIN_AUDIO_BYTES = 1024


class AudioTooSmallError(ValueError):
    """Raised when generated audio is too small to be a usable clip.

    This is a soft, content-level failure (a truncated/near-empty clip), not a
    sign that the TTS backend itself is unavailable.
    """


def generated_audio_size(path):
    try:
        size = path.stat().st_size
    except FileNotFoundError as exc:
        raise ValueError("Audio temp file is missing") from exc
    if size < MIN_AUDIO_BYTES:
        raise AudioTooSmallError(f"Audio temp file is too small: {size} bytes")
    return size


def speech_cache_key(text, voice, speed, version=CACHE_FORMAT_VERSION):
    payload = {
        "text": text,
        "voice": voice,
        "speed": round(float(speed), 3),
        "version": version,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class AudioCache:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # Active generators and waiters own their locks. Once they finish,
        # a full-deck warm-up doesn't need to retain one lock per clip.
        self._generation_locks = weakref.WeakValueDictionary()
        self._generation_locks_lock = threading.Lock()
        # Total bytes of cached mp3s, tracked incrementally so the live path
        # never has to scan the directory. None until first computed.
        self._size_lock = threading.Lock()
        self._total_bytes = None
        # One eviction at a time: two overlapping ones each work from their
        # own directory snapshot and together evict far below the target.
        self._cleanup_lock = threading.Lock()

    def path_for_key(self, key):
        return self.root / f"{key}.mp3"

    def temp_path_for_key(self, key):
        nonce = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}"
        return self.root / f"{key}.{nonce}.tmp"

    def generation_lock(self, key):
        with self._generation_locks_lock:
            lock = self._generation_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._generation_locks[key] = lock
            return lock

    def has(self, key):
        return self._is_valid_audio_file(self.path_for_key(key))

    def get(self, key):
        path = self.path_for_key(key)
        if not self._is_valid_audio_file(path):
            return None

        try:
            os.utime(path, None)
            return path
        except FileNotFoundError:
            return None

    def store_from_temp(self, key, tmp_path):
        tmp_path = Path(tmp_path)
        try:
            size = generated_audio_size(tmp_path)
        except AudioTooSmallError:
            self._remove_path(tmp_path)
            raise

        final_path = self.path_for_key(key)
        with self._size_lock:
            try:
                replaced_size = final_path.stat().st_size
            except FileNotFoundError:
                replaced_size = 0
            os.replace(tmp_path, final_path)
            if self._total_bytes is not None:
                self._total_bytes += size - replaced_size
        return final_path

    def remove(self, key):
        path = self.path_for_key(key)
        with self._size_lock:
            try:
                size = path.stat().st_size
                path.unlink()
            except FileNotFoundError:
                return
            if self._total_bytes is not None:
                self._total_bytes = max(0, self._total_bytes - size)

    def cached_keys(self, wanted=None):
        """Set of keys with usable cached audio, from a single directory scan."""
        keys = set()
        for entry in self._scan_audio_entries():
            key = entry.name[:-len(".mp3")]
            if wanted is not None and key not in wanted:
                continue
            try:
                if entry.stat().st_size >= MIN_AUDIO_BYTES:
                    keys.add(key)
            except FileNotFoundError:
                continue
        return keys

    def total_bytes(self):
        with self._size_lock:
            if self._total_bytes is None:
                total = 0
                for entry in self._scan_audio_entries():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        continue
                self._total_bytes = total
            return self._total_bytes

    def known_total_bytes(self):
        """Tracked total without touching the disk; None until computed."""
        # The UI only needs the last published snapshot. Taking _size_lock
        # here could make a monitor refresh wait for an entire eviction.
        return self._total_bytes

    def remove_all_audio_files(self):
        """Unlink every cached mp3 (slow on big caches: run off the UI thread)."""
        removed = 0
        with self._size_lock:
            self._total_bytes = None
            for entry in self._scan_audio_entries():
                try:
                    os.unlink(entry.path)
                except OSError:
                    continue
                removed += 1
        return removed

    def invalidate_size(self):
        with self._size_lock:
            self._total_bytes = None

    def cleanup_if_needed(self, max_bytes, target_bytes=None):
        """Evict old files only when the tracked total exceeds max_bytes.

        Skips when another thread is already evicting: that cleanup brings
        the cache under the limit. The total is re-checked under the lock in
        case a cleanup finished between the first check and acquiring it.
        """
        known = self.known_total_bytes()
        if known is not None and known <= max_bytes:
            return 0
        if not self._cleanup_lock.acquire(blocking=False):
            return 0
        try:
            if self.total_bytes() <= max_bytes:
                return 0
            return self.cleanup(
                max_bytes if target_bytes is None
                else min(target_bytes, max_bytes)
            )
        finally:
            self._cleanup_lock.release()

    def cleanup_temp_files(self, min_age_seconds=0):
        """Remove leftover *.tmp files.

        ``min_age_seconds`` skips recent files, so a cleanup running in the
        background never deletes a clip that is being generated right now.
        """
        removed = 0
        cutoff = time.time() - min_age_seconds
        try:
            entries = [
                entry for entry in os.scandir(self.root)
                if entry.name.endswith(".tmp")
            ]
        except OSError:
            return 0
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
                if min_age_seconds and entry.stat().st_mtime > cutoff:
                    continue
                os.unlink(entry.path)
            except OSError:
                continue
            removed += 1
        return removed

    def cleanup(self, max_bytes):
        """Evict the oldest clips until the cache is at most max_bytes."""
        with self._size_lock:
            return self._cleanup_locked(max_bytes)

    def _cleanup_locked(self, max_bytes):
        entries = []
        total_bytes = 0
        for entry in self._scan_audio_entries():
            try:
                st = entry.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, entry.path, st.st_size))
            total_bytes += st.st_size

        removed = 0
        entries.sort()
        for _, path, size in entries:
            if total_bytes <= max_bytes:
                break
            try:
                os.unlink(path)
            except FileNotFoundError:
                # Already gone (e.g. remove()): it no longer counts either.
                total_bytes -= size
            except OSError:
                # For example, Windows may refuse to unlink an open clip.
                continue
            else:
                total_bytes -= size
                removed += 1

        self._total_bytes = total_bytes
        return removed

    def _scan_audio_entries(self):
        try:
            with os.scandir(self.root) as it:
                for entry in it:
                    if entry.name.endswith(".mp3") and entry.is_file():
                        yield entry
        except FileNotFoundError:
            return

    @staticmethod
    def _remove_path(path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    @staticmethod
    def _is_valid_audio_file(path):
        # One stat call: this runs on every live cache lookup.
        try:
            st = os.stat(path)
        except OSError:
            return False
        return stat.S_ISREG(st.st_mode) and st.st_size >= MIN_AUDIO_BYTES
