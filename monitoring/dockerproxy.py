"""Read-only gate to the Docker API for the HA Lab monitor.

The only container that mounts /var/run/docker.sock. It listens on a private Docker network (no
internet, no published port) and passes on GET requests for a short list of paths only:
nodes, services, tasks, task logs, the container list and Docker's info. Everything else gets 403,
including container inspect (which would show other apps' environment variables), exec, and every
POST/DELETE. So even a fully compromised monitor container can only read cluster status and logs.
"""
import http.client
import re
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SOCK = "/var/run/docker.sock"
MAX_BODY = 16 * 1024 * 1024
ALLOW = [re.compile(p) for p in (
    r"^/_ping$", r"^/version$", r"^/info$",
    r"^/nodes$", r"^/services$", r"^/tasks$",
    r"^/tasks/[a-z0-9]{25}/logs$",
    r"^/containers/json$",
)]
VERSIONED = re.compile(r"^/v1\.\d{1,2}(/.*)$")


class UnixConnection(http.client.HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=30)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(SOCK)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def deny(self, code=403):
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path, _, query = self.path.partition("?")
        m = VERSIONED.match(path)
        bare = m.group(1) if m else path
        if not any(r.match(bare) for r in ALLOW):
            return self.deny()
        if re.search(r"follow=(1|true)", query, re.I):     # never hold a stream open
            return self.deny(400)
        c = UnixConnection()
        try:
            c.request("GET", self.path)
            r = c.getresponse()
            body = r.read(MAX_BODY + 1)[:MAX_BODY]
        except OSError:
            return self.deny(502)
        finally:
            c.close()
        self.send_response(r.status)
        self.send_header("Content-Type", r.getheader("Content-Type", "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.deny()

    do_PUT = do_DELETE = do_HEAD = do_PATCH = do_POST


class Server(ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    Server(("0.0.0.0", 2375), Handler).serve_forever()
