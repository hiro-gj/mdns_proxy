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

    class BaseHTTPRequestHandler:
        def __init__(self, client_sock, client_address, server):
            self.connection = client_sock
            self.client_address = client_address
            self.server = server
            self.headers = {}
            self.rfile = None
            self.wfile = io.BytesIO()
            self.path = ""
            self.command = ""
            self.handle()

        def handle(self):
            try:
                req_data = b""
                while b"\r\n\r\n" not in req_data:
                    chunk = self.connection.recv(1024)
                    if not chunk:
                        break
                    req_data += chunk
                    if len(req_data) > 8192:
                        break
                if not req_data or b"\r\n\r\n" not in req_data:
                    return

                header_part, body_part = req_data.split(b"\r\n\r\n", 1)
                lines = header_part.decode("utf-8", "ignore").split("\r\n")
                if not lines or not lines[0]:
                    return
                req_line = lines[0].split()
                if len(req_line) < 2:
                    return
                self.command, self.path = req_line[0], req_line[1]

                self.headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        self.headers[k.strip().lower()] = v.strip()
                        self.headers[k.strip()] = v.strip()

                try:
                    content_length = int(self.headers.get("content-length", 0))
                except ValueError:
                    content_length = 0

                if content_length > MAX_PICO_BODY_BYTES:
                    self.send_error(413, "Payload Too Large")
                    self.connection.sendall(self.wfile.getvalue())
                    return

                if 0 < content_length and len(body_part) < content_length:
                    remaining = content_length - len(body_part)
                    while remaining > 0:
                        chunk = self.connection.recv(min(remaining, 1024))
                        if not chunk:
                            break
                        body_part += chunk
                        remaining -= len(chunk)

                self.rfile = io.BytesIO(body_part[: max(0, content_length)])
                self.wfile = io.BytesIO()
                if self.command == "GET":
                    self.do_GET()
                elif self.command == "POST":
                    self.do_POST()
                self.connection.sendall(self.wfile.getvalue())
            except Exception as e:
                print("HTTP Handler error:", e)
            finally:
                try:
                    self.connection.close()
                except Exception:
                    pass

        def send_response(self, code, message=None):
            self.wfile.write(f"HTTP/1.1 {code} OK\r\n".encode())

        def send_header(self, keyword, value):
            self.wfile.write(f"{keyword}: {value}\r\n".encode())

        def end_headers(self):
            self.wfile.write(b"\r\n")

        def send_error(self, code, message=None):
            self.send_response(code)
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

        def serve_forever(self):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(self.server_address)
                s.listen(5)
                s.settimeout(0.01)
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
            for _ in range(4):
                try:
                    client_sock, client_addr = self.socket.accept()
                    client_sock.settimeout(0.5)
                    self._handle_client(client_sock, client_addr)
                except OSError:
                    break
                except Exception as e:
                    print("HTTP Server tick error:", e)
                    break

        def _handle_client(self, client_sock, client_addr):
            try:
                self.RequestHandlerClass(client_sock, client_addr, self)
            except Exception as e:
                print("HTTP Server client handling error:", e)

