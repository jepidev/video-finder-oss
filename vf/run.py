"""Shared by the long jobs (indexing, descriptions): pausing cleanly and reporting progress.

Pause = SIGTERM or SIGINT (the app's Pause button, closing the app, Ctrl-C). The job stops at once:
the clip being worked on is dropped (it isn't in the index yet, so the next run starts it over),
temporary files are deleted, the index is copied to the NAS and the folder lock is released.
"""
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import store

STOP = threading.Event()
PROGRESS = store.CACHE.parent / "progress.json"


class Stopped(Exception):
    pass


def install():
    def handler(signum, frame):
        if not STOP.is_set():
            STOP.set()
            kill_children()  # ffmpeg / Swift tools started by this job
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def check():
    if STOP.is_set():
        raise Stopped()


def kill_children():
    subprocess.run(["pkill", "-TERM", "-P", str(os.getpid())], capture_output=True)


def progress(**info):
    """What the settings page shows: phase, folder, done/total, current clip."""
    try:
        PROGRESS.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROGRESS.with_suffix(".tmp")
        tmp.write_text(json.dumps({**info, "pid": os.getpid(), "updated": time.time()}))
        tmp.replace(PROGRESS)
    except OSError:
        pass


def finished(**info):
    progress(**info, running=False)
