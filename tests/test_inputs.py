"""平台身份、输入边界与实际连接地址；仅用合成地址/响应。"""
import http.client
import json
import socket
import unittest
from unittest.mock import Mock, patch

import requests

from bili2text import inputs, network


BV = "BV1aaaaaaaaa"
YT = "AbCdEfGhI_1"


def addresses(ip="93.184.215.14", port=443):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


def redirect(location):
    response = Mock(status_code=302, headers={"Location": location})
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    return response


class InputChecks(unittest.TestCase):
    def test_identity_old_keys_and_platform_namespaces(self):
        old = inputs.media_identity(BV)
        self.assertEqual(old["id"], BV)
        self.assertEqual(old["platform"], "bilibili")
        for key in ("youtube_12345678901", "douyin_12345678901"):
            self.assertEqual(inputs.validate_media_key(key), key)
        self.assertNotEqual(inputs.media_identity("youtube_12345678901")["source_url"],
                            inputs.media_identity("douyin_12345678901")["source_url"])
        self.assertEqual(inputs.media_identity("youtube_" + YT)["video_id"], YT)
        for key in ("../" + BV, "youtube_" + YT.lower() + ".txt", "YouTube_" + YT, "douyin_1/2", "BV1aaaaaaa"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                inputs.validate_media_key(key)
        with self.assertRaisesRegex(ValueError, "大小写"):
            inputs.reject_case_collision("youtube_" + YT.lower(), ["youtube_" + YT])

    def test_direct_inputs_are_ordered_deduplicated_and_canonical(self):
        result = inputs.parse_inputs([
            f"https://www.bilibili.com/video/{BV}?p=2&token=synthetic-secret", BV,
            f"https://youtu.be/{YT}?list=ignored", f"https://www.youtube.com/watch?v={YT}&list=ignored",
            f"https://m.youtube.com/shorts/{YT}",
            "分享视频 https://www.douyin.com/video/12345678901 复制打开", "https://www.iesdouyin.com/share/video/12345678901/",
        ])
        self.assertEqual([x["id"] for x in result["accepted"]], [BV, "youtube_" + YT, "douyin_12345678901"])
        self.assertEqual(result["accepted"][0]["scope"], "all_parts")
        self.assertEqual(result["accepted"][0]["source_url"], f"https://www.bilibili.com/video/{BV}")
        self.assertEqual(len(result["duplicates"]), 4)
        self.assertFalse(result["rejected"])
        self.assertNotIn("synthetic-secret", json.dumps(result))
        self.assertNotIn("ignored", json.dumps(result))

    def test_bad_targets_and_secret_inputs_never_echo(self):
        result = inputs.parse_inputs([
            f"https://www.bilibili.com/video/{BV}?p=2&p=3",
            f"https://www.bilibili.com/video/{BV}?p=0",
            "https://www.youtube.com/playlist?list=synthetic-secret",
            f"https://user:synthetic-secret@www.youtube.com/watch?v={YT}",
            f"https://www.youtube.com.evil.example/watch?v={YT}",
            "https://127.0.0.1/", f"http://youtu.be/{YT}",
            f"https://youtu.be:444/{YT}", f"https://youtu.be/{YT}%0a",
            f"https://www.youtube.com/watch?v={YT}&v=zzzzzzzzzzz",
            "https://www.douyin.com/user/123", "https://www.douyin.com/note/123",
            f"两条 https://youtu.be/{YT} https://www.douyin.com/video/123",
            f"https://youtu.be/{YT}\x00",
            f"https://youtu.be//{YT}",
        ])
        self.assertEqual(len(result["rejected"]), 15)
        self.assertFalse(result["accepted"])
        self.assertIn("正整数", result["rejected"][0]["reason"])
        self.assertNotIn("synthetic-secret", json.dumps(result))

    def test_input_limits_and_batch_case_conflict(self):
        for value in (None, [None], [BV] * 101, ["一" * 1024] * 20, " " * 32769, ["\ud800"]):
            with self.subTest(value=str(type(value))), self.assertRaises(ValueError):
                inputs.parse_inputs(value)
        result = inputs.parse_inputs(["a" * 2049, f"https://youtu.be/{YT}", f"https://youtu.be/{YT.lower()}"])
        self.assertEqual(len(result["accepted"]), 1)
        self.assertEqual(len(result["rejected"]), 2)

    def test_short_link_uses_its_platform_proxy_and_sanitized_identity(self):
        with patch.object(inputs, "resolve_short_url", return_value=f"https://www.bilibili.com/video/{BV}") as resolve:
            result = inputs.parse_inputs(["https://b23.tv/example"], proxies={"bilibili": "http://proxy.example:8080"})
        self.assertEqual(result["accepted"][0]["id"], BV)
        self.assertEqual(resolve.call_args.args[1], "http://proxy.example:8080")
        self.assertLessEqual(resolve.call_args.kwargs["timeout"], 15)
        self.assertTrue(inputs.parse_inputs(["https://b23.tv/example"], resolve_short=False)["rejected"])

    def test_short_redirects_check_every_destination_and_cap_hops(self):
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        with patch.object(inputs, "public_session", return_value=session), patch.object(network, "_resolve", return_value=addresses()):
            session.get.side_effect = [redirect("/next"), redirect(f"https://www.bilibili.com/video/{BV}")]
            self.assertEqual(inputs._resolve_short("https://b23.tv/one", ""), f"https://www.bilibili.com/video/{BV}")
            self.assertEqual(session.get.call_count, 2)
            for target in ("https://127.0.0.1/private", f"https://www.youtube.com/watch?v={YT}", "http://b23.tv/plain"):
                session.get.side_effect = [redirect(target)]
                with self.subTest(target=target), self.assertRaises(ValueError):
                    inputs._resolve_short("https://b23.tv/one", "")
            session.get.side_effect = lambda *a, **kw: redirect("https://b23.tv/again")
            with self.assertRaisesRegex(ValueError, "次数"):
                inputs._resolve_short("https://b23.tv/one", "")

    def test_short_process_timeout_reaps_worker_and_never_passes_secrets_in_arguments(self):
        parent, child, process, ctx = Mock(), Mock(), Mock(), Mock()
        ctx.Pipe.return_value = (parent, child)
        ctx.Process.return_value = process
        process.pid = 123
        process.is_alive.side_effect = [True, False]
        parent.poll.return_value = False
        proxy = "http://user:synthetic-secret@proxy.example:8080"
        with patch.object(inputs.multiprocessing, "get_context", return_value=ctx):
            with self.assertRaisesRegex(network.NetworkError, "总时限"):
                inputs.resolve_short_url("https://b23.tv/one", proxy, timeout=0.01)
        self.assertEqual(ctx.Process.call_args.kwargs["args"], (child,))
        parent.send.assert_called_once_with(("https://b23.tv/one", proxy, None))
        self.assertLessEqual(parent.poll.call_args.args[0], 0.01)
        process.terminate.assert_called_once()
        process.join.assert_called_once_with(2)
        process.close.assert_called_once()
        parent.close.assert_called_once()

        connection = Mock()
        connection.recv.return_value = ("https://b23.tv/one", proxy, None)
        with patch.object(inputs, "_resolve_short", side_effect=requests.Timeout("synthetic-secret")):
            inputs._short_worker(connection)
        self.assertNotIn("synthetic-secret", str(connection.send.call_args))
        connection.close.assert_called_once()

    def test_short_challenge_obeys_shared_cooldown_without_exposing_body(self):
        from bili2text.governance import RequestGovernor, RequestBlocked
        from pathlib import Path
        import tempfile
        for status in (200, 403, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                governor = RequestGovernor(Path(directory) / "state.json")
                session = Mock()
                session.__enter__ = Mock(return_value=session)
                session.__exit__ = Mock(return_value=False)
                item = redirect("unused")
                item.status_code = status
                item.headers = {"Content-Type": "text/html"}
                item.iter_content.return_value = ["<html><title>安全验证</title>synthetic-secret</html>".encode()]
                item._governor_started = None
                session.get.return_value = item
                with patch.object(inputs, "public_session", return_value=session), patch.object(
                    network, "_resolve", return_value=addresses()
                ), self.assertRaises(RequestBlocked), governor.operation("short", token="one"):
                    inputs._resolve_short("https://b23.tv/one", "", governor)
                with self.assertRaises(RequestBlocked):
                    governor.check_allowed()
                self.assertEqual(session.get.call_count, 1)
                self.assertNotIn("synthetic-secret", governor.log_path.read_text())

    def test_short_worker_distinguishes_probe_failure_from_new_block(self):
        from bili2text.governance import RequestGovernor, RequestBlocked
        from pathlib import Path
        import tempfile
        for newly_blocked in (False, True):
            with self.subTest(newly_blocked=newly_blocked), tempfile.TemporaryDirectory() as directory:
                governor = RequestGovernor(Path(directory) / "state.json")
                with self.assertRaises(RequestBlocked), governor.operation("short", token="one"):
                    governor.observe("https://b23.tv/one", status=412, retry_after="0")
                connection = Mock()
                connection.recv.return_value = ("https://b23.tv/one", "",
                    {"state_path": str(governor.state_path), "interval": 0, "run_id": "test-short"})
                def failed(url, proxy, active):
                    if newly_blocked:
                        active.observe(url, status=429, retry_after="60")
                    raise network.NetworkError("invalid redirect synthetic-secret")
                with patch.object(inputs, "_resolve_short", side_effect=failed):
                    inputs._short_worker(connection)
                result = connection.send.call_args.args[0]
                self.assertNotIn("synthetic-secret", json.dumps(result))
                self.assertTrue(governor.snapshot()["paused"])
                if newly_blocked:
                    self.assertEqual(result["blocked"]["http_status"], 429)
                else:
                    self.assertIn("跳转不符合要求", result["error"])
                    self.assertNotIn("blocked", result)

    def test_short_parent_preserves_current_error_and_new_block(self):
        from bili2text.governance import RequestBlocked
        from pathlib import Path
        for message in ({"error": "短链解析失败：平台跳转不符合要求"},
                        {"blocked": {"paused": True, "http_status": 429, "reason": "平台限流"}}):
            with self.subTest(message=message):
                parent, child, process, ctx = Mock(), Mock(), Mock(), Mock()
                ctx.Pipe.return_value = (parent, child)
                ctx.Process.return_value = process
                process.pid = 123
                process.is_alive.return_value = False
                parent.poll.return_value = True
                parent.recv.return_value = message
                governor = Mock(state_path=Path("unused/state.json"), interval=0, run_id="test-short")
                expected = RequestBlocked if "blocked" in message else network.NetworkError
                with patch.object(inputs.multiprocessing, "get_context", return_value=ctx), self.assertRaises(expected) as caught:
                    inputs.resolve_short_url("https://b23.tv/one", governor=governor)
                self.assertIn("平台限流" if "blocked" in message else "跳转不符合要求", str(caught.exception))
                governor.check_allowed.assert_called_once_with({"kind": "short", "params": {"token": "one"}})
                governor.snapshot.assert_not_called()


class NetworkChecks(unittest.TestCase):
    def test_media_port_is_explicit_and_never_weakens_input_or_private_dns_checks(self):
        media_url = "https://cdn.example:4483/video"
        with patch.object(network, "_resolve", return_value=addresses(port=4483)) as dns:
            with self.assertRaises(network.NetworkError):
                network.validate_public_url(media_url)
            self.assertEqual(network.validate_public_url(media_url, allowed_ports=(443, 4483)), media_url)
            dns.assert_called_once_with("cdn.example", 4483)
            with network.public_session() as session, self.assertRaises(network.NetworkError):
                session.get(media_url)
            for port in (0, 80, 444, 65535):
                with self.assertRaises(network.NetworkError):
                    network.validate_public_url(f"https://cdn.example:{port}/video", allowed_ports=(443, 4483))
        with patch.object(network, "_resolve", return_value=addresses("127.0.0.1", 4483)), self.assertRaises(network.NetworkError):
            network.validate_public_url(media_url, allowed_ports=(443, 4483))
        self.assertTrue(inputs.parse_inputs([f"https://www.bilibili.com:4483/video/{BV}"])["rejected"])

    def test_proxy_validation_allows_explicit_local_endpoint_and_rejects_bad_ports(self):
        for proxy in ("http://127.0.0.1:0", "http://proxy.example:65536", "socks5://127.0.0.1:1080", "http://proxy.example/path", "http://" + "x" * 8192):
            with self.subTest(proxy=proxy[:40]), self.assertRaises(network.NetworkError):
                network.public_session(proxy)
        with network.public_session("http://127.0.0.1:8080") as session:
            self.assertEqual(session.proxies["https"], "http://127.0.0.1:8080")

    def test_dns_mixed_private_and_special_ranges_are_rejected(self):
        for ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "0.0.0.0", "100.64.0.1", "224.0.0.1", "::1", "fc00::1", "::ffff:127.0.0.1"):
            with self.subTest(ip=ip), patch.object(network, "_resolve", return_value=addresses() + addresses(ip)), self.assertRaises(network.NetworkError):
                network.validate_public_url("https://cdn.example/video")
        with patch.object(network, "_resolve", return_value=addresses()):
            self.assertEqual(network.validate_public_url("https://cdn.example/video"), "https://cdn.example/video")

    def test_prepared_request_pins_ip_and_retains_host_tls_and_public_response(self):
        seen = {}

        def send(adapter, prepared, **kwargs):
            seen.update(url=prepared.url, host=prepared.headers["Host"], proxy=kwargs["proxies"])
            host, options = adapter.build_connection_pool_key_attributes(prepared, True)
            self.assertEqual(host["host"], "93.184.215.14")
            self.assertEqual(options["assert_hostname"], "cdn.example")
            self.assertEqual(options["server_hostname"], "cdn.example")
            response = requests.Response()
            response.status_code, response._content = 200, b"safe"
            return response

        with patch.object(network, "_resolve", return_value=addresses()) as dns, patch.object(requests.adapters.HTTPAdapter, "send", send):
            with network.public_session("http://127.0.0.1:8080") as session:
                response = session.get("https://cdn.example/video?part=1")
        self.assertEqual(dns.call_count, 1)
        self.assertEqual(seen["url"], "https://93.184.215.14/video?part=1")
        self.assertEqual(seen["host"], "cdn.example")
        self.assertEqual(seen["proxy"]["https"], "http://127.0.0.1:8080")
        self.assertEqual(response.url, "https://cdn.example/video?part=1")

    def test_actual_redirect_is_revalidated_without_sending_to_private_address(self):
        def send(adapter, prepared, **kwargs):
            response = requests.Response()
            response.status_code, response._content = 302, b""
            response.headers["Location"] = "https://internal.example/private"
            return response

        with patch.object(network, "_resolve", side_effect=[addresses(), addresses("127.0.0.1")]), patch.object(requests.adapters.HTTPAdapter, "send", send):
            with network.public_session() as session, self.assertRaisesRegex(network.NetworkError, "非公网"):
                session.get("https://cdn.example/video")

    def test_connection_guard_blocks_dns_rebinding_and_pins_proxy_tunnel(self):
        original_dns = socket.getaddrinfo
        seen = []

        def tunnel(connection):
            seen.append((connection._tunnel_host, connection._tunnel_headers["Host"]))

        with patch.object(network, "_resolve", return_value=addresses("127.0.0.1")), patch.object(http.client.HTTPConnection, "_tunnel", tunnel):
            with network.guard_socket_connections("http://127.0.0.1:8080"):
                self.assertEqual(socket.getaddrinfo("127.0.0.1", 8080), addresses("127.0.0.1"))
                with self.assertRaises(network.NetworkError):
                    socket.getaddrinfo("cdn.example", 443)
                connection = http.client.HTTPConnection("127.0.0.1", 8080)
                connection.set_tunnel("cdn.example", 443)
                with self.assertRaises(network.NetworkError):
                    connection._tunnel()
                with patch.object(network, "_resolve", return_value=addresses()):
                    connection._tunnel()
                self.assertEqual(connection._tunnel_host, "cdn.example")
                self.assertEqual(connection._tunnel_headers["Host"], "cdn.example:443")
        self.assertEqual(seen, [("93.184.215.14", "93.184.215.14:443")])
        self.assertIs(socket.getaddrinfo, original_dns)

    def test_transport_errors_do_not_include_proxy_password_or_url(self):
        with patch.object(network, "_resolve", return_value=addresses()), patch.object(requests.adapters.HTTPAdapter, "send", side_effect=requests.ConnectionError("http://user:synthetic-secret@proxy.invalid")):
            with network.public_session() as session, self.assertRaises(network.NetworkError) as caught:
                session.get("https://cdn.example/private?secret=synthetic-secret")
        self.assertNotIn("synthetic-secret", str(caught.exception))
        with network.public_session() as session:
            for url in ("http://cdn.example/a", "https://cdn.example/a\n", "https://cdn.example/a%0a"):
                with self.assertRaises(network.NetworkError):
                    session.get(url)

    def test_timeout_and_proxy_errors_keep_safe_categories_including_body_reads(self):
        for error in (requests.Timeout, requests.exceptions.ProxyError):
            with self.subTest(error=error), patch.object(network, "_resolve", return_value=addresses()), patch.object(requests.adapters.HTTPAdapter, "send", side_effect=error("synthetic-secret")):
                with network.public_session() as session, self.assertRaises(error) as caught:
                    session.get("https://cdn.example/video")
            self.assertNotIn("synthetic-secret", str(caught.exception))

        class BrokenBody:
            def stream(self, *args, **kwargs):
                raise requests.ConnectionError("synthetic-secret-body")

        response = requests.Response()
        response.status_code, response.raw = 200, BrokenBody()
        with patch.object(network, "_resolve", return_value=addresses()), patch.object(requests.adapters.HTTPAdapter, "send", return_value=response):
            with network.public_session() as session, self.assertRaises(network.NetworkError) as caught:
                session.get("https://cdn.example/video")
        self.assertNotIn("synthetic-secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
