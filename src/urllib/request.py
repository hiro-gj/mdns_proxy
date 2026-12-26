import sys

if getattr(sys, "implementation", None) and sys.implementation.name != "micropython":
    import importlib.util
    import os as _os
    import sysconfig as _sysconfig

    _std_pkg_dir = _os.path.join(_sysconfig.get_paths()["stdlib"], "urllib")
    _parent_pkg = sys.modules.get("urllib")
    if _parent_pkg is not None and hasattr(_parent_pkg, "__path__"):
        if _std_pkg_dir not in _parent_pkg.__path__:
            _parent_pkg.__path__.insert(0, _std_pkg_dir)
    _spec = importlib.util.spec_from_file_location("urllib.request", _os.path.join(_std_pkg_dir, "request.py"))
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["urllib.request"] = _mod
    _spec.loader.exec_module(_mod)
else:
    import usocket as socket

    class Request:
        def __init__(self, url, data=None, headers=None, method="GET"):
            self.url = url
            self.data = data
            self.headers = headers or {}
            self.method = method or ("POST" if data else "GET")

        def add_header(self, key, val):
            self.headers[key] = val

    class HTTPResponse:
        def __init__(self, status=200, body=b""):
            self.status = status
            self._body = body

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            pass

        def read(self, size=None):
            return self._body if size is None else self._body[:size]

    def urlopen(request, timeout=5):
        url = request.url
        if not url.startswith("http://"):
            raise ValueError("Only http is supported")

        url_body = url[7:]
        if "/" in url_body:
            host_port, path = url_body.split("/", 1)
            path = "/" + path
        else:
            host_port, path = url_body, "/"

        if ":" in host_port:
            host, port_str = host_port.split(":", 1)
            port = int(port_str)
        else:
            host, port = host_port, 80

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            addr = socket.getaddrinfo(host, port)[0][-1]
            s.connect(addr)

            req_lines = [f"{request.method} {path} HTTP/1.0", f"Host: {host_port}", "Connection: close"]
            for k, v in request.headers.items():
                req_lines.append(f"{k}: {v}")
            if request.data and "Content-Length" not in request.headers:
                req_lines.append(f"Content-Length: {len(request.data)}")
            req_lines.append("")
            req_lines.append("")

            req_bytes = "\r\n".join(req_lines).encode("utf-8")
            if request.data:
                req_bytes += request.data
            s.sendall(req_bytes)

            chunks = []
            total = 0
            while total < 270336:
                buf = s.recv(1024)
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)
            res_data = b"".join(chunks)
            if not res_data:
                raise RuntimeError("No response from server")

            if b"\r\n\r\n" in res_data:
                head_b, body_b = res_data.split(b"\r\n\r\n", 1)
            else:
                head_b, body_b = res_data, b""

            first_line = head_b.decode("utf-8", "ignore").split("\r\n")[0]
            parts = first_line.split()
            status_code = int(parts[1]) if len(parts) >= 2 else 500
            if status_code < 200 or status_code >= 300:
                raise RuntimeError(f"HTTP error: {status_code}")

            return HTTPResponse(status=status_code, body=body_b)
        finally:
            try:
                s.close()
            except Exception:
                pass
