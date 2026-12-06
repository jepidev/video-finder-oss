"""Folder walks from the NAS helper (nas-helper/ on the NAS) instead of over SMB.

walk(top) is os.walk(top) (top-down, prune by editing dirnames) for a folder of the library: the
NAS lists it from its own disks in a second or two, where SMB takes ~45 s for the whole library
and minutes with a stat per file. Sizes and dates come with the listing: stat(path) answers from
it, so checking which files changed costs nothing more. Anything else (no helper set up, helper
down, a folder outside the library) is plain os.walk / os.stat, so results are the same either way.

Folders whose name starts with "." aren't listed (every caller skips them).

Setup, per Mac: ~/Library/Application Support/Video Finder/nas.json
  {"url": "http://192.168.1.10:8790", "mount": "/Volumes/Footage/Photos"}
("mount" = where this Mac sees the folder the helper serves; "token" if the helper has one.)
"""
import gzip
import json
import os
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import defaultdict
from types import SimpleNamespace

from . import store

CONF = store.CACHE.parent / "nas.json"
RETRY_AFTER = 300          # helper didn't answer: plain walks for this long
_conf = None
_down_until = 0.0
_stats = {}                # path as the Mac spells it -> (size, mtime), from the last listings


def _config():
    global _conf
    if _conf is None:
        try:
            _conf = json.loads(CONF.read_text())
            _conf["mount"] = _conf["mount"].rstrip("/")
        except (OSError, ValueError, KeyError):
            _conf = {}
    return _conf


def _fetch(top):
    """The helper's listing of top: raw records, or None to walk the usual way."""
    global _down_until
    conf = _config()
    mount = conf.get("mount")
    if not conf.get("url") or not mount or time.time() < _down_until:
        return None
    if top != mount and not top.startswith(mount + "/"):
        return None
    rel = unicodedata.normalize("NFC", top[len(mount):].lstrip("/"))
    req = urllib.request.Request(f"{conf['url'].rstrip('/')}/walk?path={urllib.parse.quote(rel)}",
                                 headers={"X-Token": conf.get("token", "")})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
        return data
    except Exception as e:
        if getattr(e, "code", None) == 404:      # not on the NAS (yet): same answer as os.walk
            return b""
        _down_until = time.time() + RETRY_AFTER
        print(f"NAS helper not answering ({e}); listing over the network share for now", file=sys.stderr, flush=True)
        return None


def _mac_names(dirpath, names):
    """The names as this Mac spells them. The NAS keeps names composed (NFC); over SMB some
    accented ones come back decomposed, and Video Finder keys its index copies on the exact path.
    Only folders with accented names are listed over SMB, to read their spelling."""
    if all(n.isascii() for n in names):
        return names
    try:
        here = {unicodedata.normalize("NFC", n): n for n in os.listdir(dirpath)}
    except OSError:
        return names
    return [here.get(unicodedata.normalize("NFC", n), n) for n in names]


def walk(top):
    top = os.path.abspath(os.fspath(top))
    data = _fetch(top)
    if data is None:
        yield from os.walk(top)
        return
    kids = defaultdict(lambda: ([], []))   # NAS rel dir -> (dir names, [(file name, size, mtime)])
    for rec in data.split(b"\0"):
        if not rec:
            continue
        kind, size, mtime, rel = rec.decode("utf-8", "surrogateescape").split("\t", 3)
        parent, name = os.path.split(rel)
        if kind == "d":
            kids[parent][0].append(name)
        else:
            kids[parent][1].append((name, int(size), float(mtime)))
    if not kids and not os.path.isdir(top):
        return
    stack = [("", top)]
    while stack:
        rel, dirpath = stack.pop()
        dirs, files = kids.get(rel, ([], []))
        dirs = sorted(dirs)
        fnames = _mac_names(dirpath, [f[0] for f in files])
        for mac, (_, size, mtime) in zip(fnames, files):
            _stats[os.path.join(dirpath, mac)] = (size, mtime)
        mac_dirs = _mac_names(dirpath, dirs)
        nas_of = dict(zip(mac_dirs, dirs))
        dirnames = list(mac_dirs)
        yield dirpath, dirnames, fnames
        # what's left in dirnames after the caller pruned it, in its order (like os.walk)
        for d in reversed(dirnames):
            if d in nas_of:
                stack.append((os.path.join(rel, nas_of[d]), os.path.join(dirpath, d)))


def stat(path):
    """Size and date (.st_size, .st_mtime) from the last listing that saw the file, else os.stat."""
    got = _stats.get(os.fspath(path))
    if got:
        return SimpleNamespace(st_size=got[0], st_mtime=got[1])
    return os.stat(path)
