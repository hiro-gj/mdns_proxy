import sys

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython":
    import importlib.util
    import os as _os
    import sysconfig as _sysconfig

    _std_pkg_dir = _os.path.join(_sysconfig.get_paths()["stdlib"], "http")
    _parent_pkg = sys.modules.get("http")
    if _parent_pkg is not None and hasattr(_parent_pkg, "__path__"):
        if _std_pkg_dir not in _parent_pkg.__path__:
            _parent_pkg.__path__.insert(0, _std_pkg_dir)
    _spec = importlib.util.spec_from_file_location("http.server", _os.path.join(_std_pkg_dir, "server.py"))
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["http.server"] = _mod
    _spec.loader.exec_module(_mod)
else:
    import io
    import time
    import usocket as socket

    MAX_PICO_BODY_BYTES = 262144
    MAX_HEADER_BYTES = 8192
    MAX_REQUEST_TIMEOUT_MS = 5000
    READ_SIZE = 512

    def _monotonic_ms():
        if hasattr(time, "ticks_ms"):
            return time.ticks_ms()
        return int(time.monotonic() * 1000)

    def _elapsed_ms(start_ms):
        if hasattr(time, "ticks_diff"):
            return time.ticks_diff(time.ticks_ms(), start_ms)
        return int(time.monotonic() * 1000) - start_ms

    class BaseHTTPRequestHandler:
        def __init__(self, client_sock, client_address, server, deferred=False):
            self.connection = client_sock
            self.client_address = client_address
            self.server = server
            self.headers = {}
            self.rfile = None
            self.wfile = io.BytesIO()
            self.path = ""
            self.command = ""
            self._start = _monotonic_ms()
            self._head = bytearray()
            self._remaining = 0
            if not deferred:
                while self.step():
                    pass

        def _parse_headers(self, head):
            lines = bytes(head).decode("utf-8").split("\r\n")
            self.command, self.path, _version = lines[0].split()
            for line in lines[1:]:
                key, value = line.split(":", 1)
                key = key.strip().lower()
                if not key or key == "transfer-encoding" or key in self.headers:
                    raise ValueError("Ambiguous headers")
                self.headers[key] = value.strip()
            size = self.headers.get("content-length", "0")
            if not size or any(c < "0" or c > "9" for c in size):
                raise ValueError("Invalid Content-Length")
            self._remaining = int(size) if len(size) <= 9 else MAX_PICO_BODY_BYTES + 1

        def _receive(self):
            # 1 tick 1 read。分割ヘッダー・本文の待機中も UDP へ制御を返す。
            if _elapsed_ms(self._start) >= MAX_REQUEST_TIMEOUT_MS:
                self.send_error(408, "Request Timeout")
                return False
            size = READ_SIZE if self._head is not None else min(READ_SIZE, self._remaining)
            try:
                chunk = self.connection.recv(size)
            except OSError as exc:
                if exc.args and exc.args[0] in (11, 110):
                    return True
                raise
            if not chunk:
                return False
            if self._head is not None:
                start = max(0, len(self._head) - 3)
                self._head.extend(chunk)
                end = self._head.find(b"\r\n\r\n", start)
                if (len(self._head) if end < 0 else end + 4) > MAX_HEADER_BYTES:
                    self.send_error(431, "Headers Too Large")
                    return False
                if end < 0:
                    return True
                try:
                    self._parse_headers(self._head[:end])
                except ValueError:
                    self.send_error(400, "Bad Request")
                    return False
                chunk = self._head[end + 4 :]
                self._head = None
                if self._remaining > MAX_PICO_BODY_BYTES:
                    self.send_error(413, "Payload Too Large")
                    return False
                if self.command != "POST" and self._remaining:
                    self.send_error(400, "Unexpected Body")
                    return False
                if self.command == "POST" and hasattr(self, "prepare_post"):
                    self._post_auth = self.prepare_post()
                    utick = getattr(self.server, "udp_tick", None)
                    if utick is not None:
                        utick()
                    if not self._post_auth[0]:
                        return False
                self.rfile = io.BytesIO()
            if len(chunk) > self._remaining:
                self.send_error(400, "Invalid Payload Size")
                return False
            self.rfile.write(chunk)
            self._remaining -= len(chunk)
            return self._remaining > 0

        def step(self):
            pending = False
            try:
                pending = self._receive()
                if pending:
                    return True
                if self.rfile is not None and not self._remaining and not self.wfile.tell():
                    if _elapsed_ms(self._start) >= MAX_REQUEST_TIMEOUT_MS:
                        self.send_error(408, "Request Timeout")
                        self.connection.sendall(self.wfile.getvalue())
                        return False
                    self.rfile.seek(0)
                    if self.command == "GET":
                        self.do_GET()
                    elif self.command == "POST":
                        self.do_POST()
                    else:
                        self.send_error(405, "Method Not Allowed")
                if self.wfile.tell():
                    utick = getattr(self.server, "udp_tick", None)
                    if utick is not None:
                        utick()
                    if hasattr(self.connection, "settimeout"):
                        self.connection.settimeout(0.25)
                    self.connection.sendall(self.wfile.getvalue())
            except Exception as e:
                print("HTTP Handler error:", e)
            finally:
                if not pending:
                    self.connection.close()
            return False

        def send_response(self, code, message=None):
            reason = message or ("OK" if code < 400 else "Error")
            self.wfile.write(f"HTTP/1.1 {code} {reason}\r\n".encode())

        def send_header(self, keyword, value):
            self.wfile.write(f"{keyword}: {value}\r\n".encode())

        def end_headers(self):
            self.wfile.write(b"\r\n")

        def send_error(self, code, message=None):
            self.send_response(code, message)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(f"Error {code}: {message or 'Unknown'}\r\n".encode())

    class HTTPServer:
        def __init__(self, server_address, RequestHandlerClass):
            self.server_address = server_address
            self.RequestHandlerClass = RequestHandlerClass
            self.db = None
            self.sys_config = None
            self.socket = None
            self._pending = None
            self.accepted_count = 0
            self.enomem_accept = 0

        def consume_stats(self):
            snap = {"tcp_in": self.accepted_count, "enomem_accept": self.enomem_accept}
            self.accepted_count = 0
            self.enomem_accept = 0
            return snap

        def serve_forever(self):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(self.server_address)
                s.listen(2)
                s.settimeout(0)
                self.socket = s
                print(f"HTTP Server serving on {self.server_address[0]}:{self.server_address[1]}")
            except Exception as e:
                print("Failed to bind HTTP server port:", e)
                return

            while True:
                self.tick()
                time.sleep(0.1)

        def tick(self):
            if not self.socket:
                return
            if self._pending is None:
                try:
                    client_sock, client_addr = self.socket.accept()
                except OSError as exc:
                    if exc.args and exc.args[0] == 12:
                        self.enomem_accept += 1
                    return
                self.accepted_count += 1
                try:
                    client_sock.settimeout(0)
                    self._pending = self.RequestHandlerClass(client_sock, client_addr, self, deferred=True)
                except Exception:
                    client_sock.close()
                    raise
            handler = self._pending
            self._pending = None
            if handler.step():
                self._pending = handler
