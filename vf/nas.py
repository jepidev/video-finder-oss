"""Is the NAS answering? And small NAS checks that never hold up a request.

When the NAS is overloaded (another app transcoding the library, say), one file check can take
minutes. Requests that only need a small file's stamp (hidden rules, people file) use `cached`:
they wait at most a second, then go on with the last answer while the check finishes in the
background. `slow()` says how long the oldest NAS check has been waiting, so the apps can say
"the NAS is slow to answer" instead of looking frozen.
"""
import os
import threading
import time

SLOW = 3.0       # seconds a check may take before the NAS counts as slow
PROBE_EVERY = 5  # seconds between background checks

_lock = threading.Lock()
_cache = {}      # key -> (value, when)
_running = {}    # key -> Event set when that check finished
_started = {}    # key -> when the check still running began


def cached(key, fn, max_age=5.0, wait=1.0):
    """fn()'s answer, at most max_age seconds old. Waits for the NAS at most `wait` seconds, then
    returns the last answer (None before the first one); the check carries on in the background
    and its answer is there for the next call."""
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[1] < max_age:
            return hit[0]
        done = _running.get(key)
        if done is None:
            done = _running[key] = threading.Event()
            _started[key] = now
            threading.Thread(target=_run, args=(key, fn, done), daemon=True).start()
    done.wait(wait)
    with _lock:
        hit = _cache.get(key)
    return hit[0] if hit else None


def forget(key):
    """The next cached(key, ...) asks again (after this Mac changed that file itself)."""
    with _lock:
        _cache.pop(key, None)


def _run(key, fn, done):
    try:
        value = fn()
    except Exception:
        value = None
    with _lock:
        _cache[key] = (value, time.time())
        _running.pop(key, None)
        _started.pop(key, None)
    done.set()


def signature(path):
    """"size:mtime" of a file, or None when it isn't there."""
    try:
        st = os.stat(path)
        return f"{st.st_size}:{st.st_mtime}"
    except (OSError, TypeError):
        return None


def slow():
    """Seconds the oldest NAS check has been waiting, when that's more than SLOW; else None."""
    with _lock:
        oldest = min(_started.values(), default=None)
    if oldest is None:
        return None
    waited = time.time() - oldest
    return round(waited, 1) if waited > SLOW else None


def watch(path_fn):
    """Background: check one small file on the NAS every few seconds, so slow() notices a stuck
    NAS even when nothing else is asking it anything."""
    def loop():
        while True:
            p = path_fn()
            if p is not None:
                cached(("probe",), lambda: signature(p), max_age=0, wait=0)
            time.sleep(PROBE_EVERY)
    threading.Thread(target=loop, daemon=True).start()
