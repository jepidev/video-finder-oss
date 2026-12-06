"""Video Finder's helper on the NAS: lists folders from the NAS's own disks, so the Mac doesn't
walk the library over SMB (a large library: seconds here, much longer over SMB, minutes with a stat per file).

  GET /health                    {"ok": true, "root": "/photos"}
  GET /walk?path=2026&hidden=0   gzip; records separated by NUL, fields by TAB:
                                   d <TAB> 0 <TAB> 0 <TAB> rel/dir
                                   f <TAB> size <TAB> mtime <TAB> rel/file
                                 rel paths are relative to ROOT/path. hidden=0 leaves out folders
                                 whose name starts with "." (what the Mac skips anyway).

The library is mounted read-only: this helper can't change anything.
"""
import gzip
import hmac
import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.environ.get("ROOT", "/photos").rstrip("/")
PORT = int(os.environ.get("PORT", "8790"))
TOKEN = os.environ.get("TOKEN", "")


def resolve(rel):
    """ROOT/rel, refusing anything that leaves ROOT."""
    path = os.path.realpath(os.path.join(ROOT, rel.lstrip("/")))
    if path != ROOT and not path.startswith(ROOT + "/"):
        raise ValueError("outside the library")
    return path


def walk(path, hidden):
    prune = [] if hidden else ["(", "-mindepth", "1", "-type", "d", "-name", ".*", "-prune", ")", "-o"]
    argv = (["find", path] + prune +
            ["(", "-mindepth", "1", "-type", "d", "-printf", r"d\t0\t0\t%P\0", ")", "-o",
             "(", "-type", "f", "-printf", r"f\t%s\t%T@\t%P\0", ")", "-o",
             "(", "-type", "l", "-printf", r"f\t%s\t%T@\t%P\0", ")"])
    r = subprocess.run(argv, capture_output=True)
    if r.returncode not in (0, 1) or (r.returncode == 1 and not r.stdout):
        raise OSError(r.stderr.decode(errors="replace")[-300:])
    return r.stdout


class Web(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", gz=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if gz:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if TOKEN and not hmac.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self.send(401, b'{"error": "token"}')
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/health":
            return self.send(200, json.dumps({"ok": True, "root": ROOT}).encode())
        if url.path == "/walk":
            try:
                path = resolve(q.get("path", [""])[0])
                if not os.path.isdir(path):
                    return self.send(404, b'{"error": "not a folder"}')
                data = walk(path, q.get("hidden", ["0"])[0] == "1")
            except ValueError as e:
                return self.send(400, json.dumps({"error": str(e)}).encode())
            except OSError as e:
                return self.send(500, json.dumps({"error": str(e)}).encode())
            return self.send(200, gzip.compress(data, 1), "application/octet-stream", gz=True)
        self.send(404, b"{}")


if __name__ == "__main__":
    print(f"Video Finder NAS helper: {ROOT} on port {PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Web).serve_forever()
