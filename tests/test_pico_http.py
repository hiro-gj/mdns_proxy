import errno
import os
import sys
import unittest
from unittest import mock

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import pico_http  # noqa: E402
import scheduler  # noqa: E402


class TestPicoHttp(unittest.TestCase):
    def setUp(self):
        self.sock = mock.Mock()
        self.sock.connect.side_effect = OSError(errno.EINPROGRESS)
        self.sock.send.side_effect = lambda chunk: min(32, len(chunk))
        self.tick = mock.Mock()
        self.url = "http://192.0.2.1:53080/api/merged-records"
        for target, value in (("socket.socket", self.sock), ("select.select", ([self.sock], [], []))):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_fragmented_response_and_wait(self):
        pico_http.select.select.side_effect = [([], [], [])] + [([self.sock], [], [])] * 16
        self.sock.recv.side_effect = [
            OSError(errno.EAGAIN),
            b"HTTP/1.0 200 OK\r\ncOntEnt-LenGth: 3\r",
            b"\n\r\n[",
            b" ]",
        ]
        self.assertEqual(pico_http.exchange(self.url, {}, None, 3, self.tick), [])
        self.tick.assert_called_once()
        self.sock.close.assert_called_once()
        self.assertGreater(self.sock.send.call_count, 1)

    def test_incomplete_or_unframed_sync_fails_closed(self):
        for header in (
            b"Content-Length: 3",
            b"Content-Length: 1",
            b"Content-Length: 9",
            b"X: y",
            b"Content-Length: 2\r\nContent-Length: 2",
            b"Transfer-Encoding: chunked",
        ):
            with self.subTest(header=header):
                self.sock.reset_mock()
                self.sock.recv.side_effect = [b"HTTP/1.0 200 OK\r\n" + header + b"\r\n\r\n[]", b""]
                with self.assertRaises(ValueError):
                    pico_http.exchange(self.url, {}, None, 8, self.tick)
                self.sock.close.assert_called_once()

    def test_deadline_includes_connect_and_send(self):
        with mock.patch.object(pico_http, "_now", side_effect=[0, 4800, 5000]):
            with self.assertRaises(OSError):
                pico_http.exchange(self.url, {}, None, 512, self.tick)
        self.sock.close.assert_called_once()
        self.sock.recv.assert_not_called()

    def test_rp2_requires_explicit_push_success(self):
        with mock.patch.object(sys, "platform", "rp2"):
            for reply in (b'{"status":"success"}', b"{}"):
                self.sock.recv.side_effect = [
                    b"HTTP/1.0 201 Created\r\nContent-Length: %d\r\n\r\n" % len(reply) + reply,
                    b"",
                ]
                url = self.url.replace("merged-records", "other-records")
                if reply == b"{}":
                    with self.assertRaises(ValueError):
                        scheduler._http_post_json(url, b"{}", {}, True, self.tick)
                else:
                    scheduler._http_post_json(url, b"{}", {}, True, self.tick)

    def test_socket_enomem_drains_via_tick_and_retries(self):
        pico_http.consume_stats()
        pico_http.socket.socket.side_effect = [
            OSError(errno.ENOMEM),
            OSError(errno.ENOMEM),
            self.sock,
        ]
        self.sock.recv.side_effect = [b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n[]", b""]
        with mock.patch.object(pico_http.time, "sleep"):
            self.assertEqual(pico_http.exchange(self.url, {}, None, 16, self.tick), [])
        st = pico_http.consume_stats()
        self.assertEqual(st["enomem_socket"], 2)
        self.assertEqual(st["tcp_out"], 1)
        self.assertEqual(st["tcp_fail"], 0)
        self.assertGreaterEqual(self.tick.call_count, 2)

        # 全リトライ枯渇時は fail カウントして例外送出
        pico_http.socket.socket.side_effect = [OSError(errno.ENOMEM)] * 4
        with mock.patch.object(pico_http.time, "sleep"):
            with self.assertRaises(OSError):
                pico_http.exchange(self.url, {}, None, 16, self.tick)
        st2 = pico_http.consume_stats()
        self.assertEqual(st2["enomem_socket"], 4)
        self.assertEqual(st2["tcp_fail"], 1)

    def test_udp_tick_drains_even_when_socket_immediately_ready(self):
        utick = mock.Mock()
        self.sock.recv.side_effect = [
            b"HTTP/1.0 200 OK\r\nContent-Length: 4\r\n\r\n",
            b"[",
            b" ",
            b"]\n",
        ]
        self.assertEqual(pico_http.exchange(self.url, {}, None, 16, self.tick, udp_tick=utick), [])
        self.tick.assert_not_called()
        self.assertGreaterEqual(utick.call_count, 3)


if __name__ == "__main__":
    unittest.main()
