from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import stat
import threading
import unittest
from urllib.error import HTTPError
import urllib.request

from tests._sandbox import IsolatedMemoryTestCase
from trimemory.config import AppConfig, ProviderConfig, load_config, save_config
from trimemory.ui.server import create_ui_server


class ProviderUiConfigTests(IsolatedMemoryTestCase):
    def _start_ui(self, config: AppConfig | None = None):
        server = create_ui_server(memory_home=self.home, port=0, config=config)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def req(
            method: str,
            path: str,
            body: dict | None = None,
            origin: str | None = None,
        ) -> tuple[int, dict]:
            headers = {"Host": f"127.0.0.1:{port}"}
            if origin is not None:
                headers["Origin"] = origin
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            r = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=raw,
                headers=headers,
                method=method,
            )
            try:
                with opener.open(r, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as err:
                try:
                    return err.code, json.loads(err.read().decode("utf-8"))
                finally:
                    err.close()

        return server, port, opener, req

    def test_get_and_put_providers_masking_persistence_and_origin_guard(self) -> None:
        os.environ["TRIMEMORY_TEST_KEY_ENV"] = "env-secret-value"
        initial = AppConfig()
        initial.stage1_provider = ProviderConfig(
            type="openai-responses",
            model="gpt-4.1-mini",
            base_url="https://api.example.com/v1",
            api_key="sk-stage1-secret-9876",
            api_key_env="TRIMEMORY_TEST_KEY_ENV",
            reasoning_effort="low",
            strict_schema=True,
            timeout_sec=240,
            extra_headers={"X-Custom-One": "alpha"},
        )
        initial.stage2_provider = ProviderConfig(
            type="agy-cli",
            model="gemini-2.5-pro",
            base_url="",
            api_key="",
            api_key_env="",
            reasoning_effort="medium",
            timeout_sec=1800,
        )
        initial.provider_presets["my_gateway"] = {
            "type": "openai-chat",
            "base_url": "http://127.0.0.1:8888/v1",
            "model": "qwen-plus",
            "api_key": "sk-preset-secret-4321",
        }
        save_config(initial, self.home)

        server, port, opener, req = self._start_ui()
        try:
            # Cross-origin blocked
            code_bad, _ = req("GET", "/api/providers", origin="https://evil.example")
            self.assertEqual(code_bad, 403)

            # GET masks secrets and exposes metadata
            code, data = req("GET", "/api/providers")
            self.assertEqual(code, 200)
            self.assertEqual(data["stage1"]["type"], "openai-responses")
            self.assertEqual(data["stage1"]["model"], "gpt-4.1-mini")
            self.assertTrue(data["stage1"]["has_api_key"])
            self.assertEqual(data["stage1"]["api_key_masked"], "sk-…9876")
            self.assertTrue(data["stage1"]["api_key_env_set"])
            self.assertNotIn("api_key", data["stage1"])
            self.assertEqual(data["stage2"]["type"], "agy-cli")
            self.assertFalse(data["stage2"]["has_api_key"])
            self.assertEqual(data["presets"]["my_gateway"]["api_key"], "")
            self.assertEqual(data["presets"]["my_gateway"]["api_key_masked"], "sk-…4321")
            self.assertIn("agy-cli", data["supported_types"])
            self.assertIn("codex-cli", data["supported_types"])

            # PUT with blank api_key preserves existing saved secret; stage2 switched to openai-chat with new secret
            code, updated = req(
                "PUT",
                "/api/providers",
                {
                    "stage1": {
                        "type": "openai-responses",
                        "model": "gpt-4.1",
                        "base_url": "https://api.example.com/v1",
                        "api_key_env": "TRIMEMORY_TEST_KEY_ENV",
                        "api_key": "",
                        "reasoning_effort": "high",
                        "strict_schema": False,
                        "timeout_sec": 320,
                        "extra_headers": {"X-Stage": "one"},
                    },
                    "stage2": {
                        "type": "openai-chat",
                        "model": "deepseek-chat",
                        "base_url": "https://api.deepseek.com/v1",
                        "api_key_env": "DEEPSEEK_API_KEY",
                        "api_key": "sk-new-stage2-5555",
                        "strict_schema": True,
                        "timeout_sec": 450,
                        "extra_headers": {"X-Stage": "two"},
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(updated["status"], "ok")
            self.assertTrue(updated["stage1"]["has_api_key"])
            self.assertEqual(updated["stage1"]["api_key_masked"], "sk-…9876")
            self.assertEqual(updated["stage2"]["api_key_masked"], "sk-…5555")

            # Verify disk persistence & 0600 mode
            cfg_path = self.home / "config.json"
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
            disk_cfg = load_config(self.home)
            self.assertEqual(disk_cfg.stage1_provider.model, "gpt-4.1")
            self.assertEqual(disk_cfg.stage1_provider.api_key, "sk-stage1-secret-9876")
            self.assertEqual(disk_cfg.stage1_provider.reasoning_effort, "high")
            self.assertFalse(disk_cfg.stage1_provider.strict_schema)
            self.assertEqual(disk_cfg.stage1_provider.extra_headers, {"X-Stage": "one"})
            self.assertEqual(disk_cfg.stage2_provider.type, "openai-chat")
            self.assertEqual(disk_cfg.stage2_provider.api_key, "sk-new-stage2-5555")

            # Clear stage1 key explicitly, switch stage2 to codex-cli (clears HTTP fields)
            code, cleared = req(
                "PUT",
                "/api/providers",
                {
                    "stage1": {
                        "type": "openai-responses",
                        "model": "gpt-4.1",
                        "base_url": "https://api.example.com/v1",
                        "api_key_env": "OPENAI_API_KEY",
                        "api_key": "",
                        "clear_api_key": True,
                        "timeout_sec": 300,
                    },
                    "stage2": {
                        "type": "codex-cli",
                        "model": "o4-mini",
                        "cli_bin": "/usr/local/bin/codex",
                        "timeout_sec": 600,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(cleared["stage1"]["has_api_key"])
            self.assertEqual(cleared["stage2"]["type"], "codex-cli")
            self.assertEqual(cleared["stage2"]["base_url"], "")
            self.assertFalse(cleared["stage2"]["has_api_key"])

            disk_cfg2 = load_config(self.home)
            self.assertEqual(disk_cfg2.stage1_provider.api_key, "")
            self.assertEqual(disk_cfg2.stage2_provider.type, "codex-cli")
            self.assertEqual(disk_cfg2.stage2_provider.cli_bin, "/usr/local/bin/codex")
            self.assertEqual(disk_cfg2.stage2_provider.api_key, "")
            self.assertEqual(disk_cfg2.stage2_provider.extra_headers, {})

            # Verify static HTML contains provider panel landmarks
            with opener.open(
                urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": f"127.0.0.1:{port}"}),
                timeout=5,
            ) as resp:
                html = resp.read().decode("utf-8")
            for token in (
                'id="providers-card"',
                'id="prov-s1-type"',
                'id="prov-s2-type"',
                'id="prov-s1-test"',
                'id="prov-s2-test"',
                'id="prov-copy-s1-to-s2"',
                'id="save-providers"',
            ):
                self.assertIn(token, html)
        finally:
            server.shutdown()
            server.server_close()

    def test_put_providers_validation_rejects_bad_inputs(self) -> None:
        valid_s2 = {"type": "claude-cli", "model": "claude-sonnet-4-5", "timeout_sec": 600}
        server, _, _, req = self._start_ui()
        try:
            bad_stage1_cases = [
                {"type": "unknown-driver", "model": "m", "timeout_sec": 300},
                {"type": "codex-cli", "model": "   ", "timeout_sec": 300},
                {"type": "openai-responses", "model": "gpt-4.1", "base_url": "ftp://bad.host/v1", "timeout_sec": 300},
                {"type": "openai-chat", "model": "gpt-4.1", "base_url": "not-a-url", "timeout_sec": 300},
                {"type": "agy-cli", "model": "gemini-2.5-pro", "timeout_sec": 5},
                {"type": "agy-cli", "model": "gemini-2.5-pro", "timeout_sec": 99999},
                {"type": "agy-cli", "model": "gemini-2.5-pro", "timeout_sec": True},
                {"type": "agy-cli", "model": "gemini-2.5-pro", "reasoning_effort": "ultra", "timeout_sec": 600},
                {"type": "openai-chat", "model": "gpt-4.1", "api_key_env": "123_INVALID", "timeout_sec": 300},
                {
                    "type": "openai-chat",
                    "model": "gpt-4.1",
                    "extra_headers": {"X-Bad": "val\r\nInjected: 1"},
                    "timeout_sec": 300,
                },
                {"type": "openai-chat", "model": "gpt-4.1", "extra_headers": ["not-a-dict"], "timeout_sec": 300},
            ]
            for bad_s1 in bad_stage1_cases:
                code, err = req("PUT", "/api/providers", {"stage1": bad_s1, "stage2": valid_s2})
                self.assertEqual(code, 400, f"expected 400 for {bad_s1!r}, got {code} {err!r}")
        finally:
            server.shutdown()
            server.server_close()

    def test_provider_connectivity_probe_cli_and_http(self) -> None:
        # 1. Create a fake executable CLI script inside sandbox
        fake_bin = self.root / "bin" / "mock-codex"
        fake_bin.parent.mkdir(parents=True, exist_ok=True)
        fake_bin.write_text(
            "#!/bin/sh\necho \"mock-codex 9.9.9 internal=${TRIMEMORY_INTERNAL:-0}\"\n",
            encoding="utf-8",
        )
        fake_bin.chmod(0o755)

        # 2. Spin up a local loopback mock OpenAI API server
        observed: dict[str, object] = {"auth": "", "custom": "", "mode": "ok"}

        class MockOpenAIHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                observed["auth"] = self.headers.get("Authorization", "")
                observed["custom"] = self.headers.get("X-Test-Trace", "")
                mode = observed["mode"]
                if mode == "401":
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":"unauthorized"}')
                    return
                if mode == "404":
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b'{"error":"not found"}')
                    return
                body = json.dumps(
                    {"object": "list", "data": [{"id": "gpt-4.1-mini"}, {"id": "gpt-4.1"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        mock_api = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
        mock_port = mock_api.server_address[1]
        mock_thread = threading.Thread(target=mock_api.serve_forever, daemon=True)
        mock_thread.start()

        # Save an existing secret for stage1 so we verify blank candidate inherits it
        cfg = AppConfig()
        cfg.stage1_provider = ProviderConfig(
            type="openai-responses",
            model="gpt-4.1-mini",
            base_url=f"http://127.0.0.1:{mock_port}/v1",
            api_key="sk-saved-probe-token",
            api_key_env="OPENAI_API_KEY",
            timeout_sec=300,
        )
        save_config(cfg, self.home)

        server, _, _, req = self._start_ui()
        try:
            # CLI probe: valid executable & TRIMEMORY_INTERNAL=1
            code, res_cli_ok = req(
                "POST",
                "/api/providers/test",
                {
                    "stage": "stage2",
                    "provider": {
                        "type": "codex-cli",
                        "model": "o4-mini",
                        "cli_bin": str(fake_bin),
                        "timeout_sec": 600,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_cli_ok["ok"])
            self.assertEqual(res_cli_ok["kind"], "cli")
            self.assertIn("mock-codex 9.9.9 internal=1", res_cli_ok["version"])

            # CLI probe: missing binary
            code, res_cli_miss = req(
                "POST",
                "/api/providers/test",
                {
                    "stage": "stage2",
                    "provider": {
                        "type": "codex-cli",
                        "model": "o4-mini",
                        "cli_bin": str(self.root / "bin" / "does-not-exist"),
                        "timeout_sec": 600,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(res_cli_miss["ok"])
            self.assertEqual(res_cli_miss["kind"], "cli")

            # HTTP probe: 200 matched model + inherited saved key + extra header
            code, res_http_ok = req(
                "POST",
                "/api/providers/test",
                {
                    "stage": "stage1",
                    "provider": {
                        "type": "openai-responses",
                        "model": "gpt-4.1-mini",
                        "base_url": f"http://127.0.0.1:{mock_port}/v1",
                        "api_key": "",
                        "api_key_env": "OPENAI_API_KEY",
                        "extra_headers": {"X-Test-Trace": "trace-42"},
                        "timeout_sec": 300,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_http_ok["ok"])
            self.assertEqual(res_http_ok["http_status"], 200)
            self.assertEqual(res_http_ok["model_count"], 2)
            self.assertTrue(res_http_ok["model_listed"])
            self.assertTrue(res_http_ok["has_key"])
            self.assertEqual(observed["auth"], "Bearer sk-saved-probe-token")
            self.assertEqual(observed["custom"], "trace-42")

            # HTTP probe: 200 unlisted model
            code, res_unlisted = req(
                "POST",
                "/api/providers/test",
                {
                    "stage": "stage1",
                    "provider": {
                        "type": "openai-chat",
                        "model": "custom-unlisted-model",
                        "base_url": f"http://127.0.0.1:{mock_port}/v1",
                        "api_key": "sk-override",
                        "timeout_sec": 300,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_unlisted["ok"])
            self.assertFalse(res_unlisted["model_listed"])
            self.assertEqual(observed["auth"], "Bearer sk-override")

            # HTTP probe: 401 auth failure
            observed["mode"] = "401"
            code, res_401 = req(
                "POST",
                "/api/providers/test",
                {
                    "stage": "stage1",
                    "provider": {
                        "type": "openai-responses",
                        "model": "gpt-4.1",
                        "base_url": f"http://127.0.0.1:{mock_port}/v1",
                        "timeout_sec": 300,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(res_401["ok"])
            self.assertEqual(res_401["http_status"], 401)

            # HTTP probe: 404 on /models still reports endpoint reachable
            observed["mode"] = "404"
            code, res_404 = req(
                "POST",
                "/api/providers/test",
                {
                    "stage": "stage1",
                    "provider": {
                        "type": "openai-chat",
                        "model": "gpt-4.1",
                        "base_url": f"http://127.0.0.1:{mock_port}/v1",
                        "timeout_sec": 300,
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_404["ok"])
            self.assertEqual(res_404["http_status"], 404)

            # Invalid stage name rejected
            code_bad_stage, _ = req(
                "POST",
                "/api/providers/test",
                {"stage": "stage3", "provider": {"type": "codex-cli", "model": "o4-mini", "timeout_sec": 600}},
            )
            self.assertEqual(code_bad_stage, 400)
        finally:
            server.shutdown()
            server.server_close()
            mock_api.shutdown()
            mock_api.server_close()

    def test_put_providers_preserves_other_config_and_refreshes_live_cfg(self) -> None:
        custom_cfg = AppConfig()
        custom_cfg.schedule.scan_interval_minutes = 45
        custom_cfg.schedule.consolidate_hour = 3
        custom_cfg.language = "zh"
        custom_cfg.provider_presets["custom_local"] = {
            "type": "openai-chat",
            "base_url": "http://127.0.0.1:8317/v1",
            "model": "qwen3-coder",
        }
        save_config(custom_cfg, self.home)

        server, _, _, req = self._start_ui(config=custom_cfg)
        try:
            code, _ = req(
                "PUT",
                "/api/providers",
                {
                    "stage1": {"type": "agy-cli", "model": "gemini-4-hydrogen-medium", "reasoning_effort": "medium", "timeout_sec": 1800},
                    "stage2": {"type": "claude-cli", "model": "claude-sonnet-4-5", "timeout_sec": 600},
                },
            )
            self.assertEqual(code, 200)
            # In-memory cfg mutated immediately
            self.assertEqual(custom_cfg.stage1_provider.type, "agy-cli")
            self.assertEqual(custom_cfg.stage1_provider.model, "gemini-4-hydrogen-medium")
            self.assertEqual(custom_cfg.stage2_provider.type, "claude-cli")
            # Unrelated settings preserved on disk
            disk_cfg = load_config(self.home)
            self.assertEqual(disk_cfg.schedule.scan_interval_minutes, 45)
            self.assertEqual(disk_cfg.schedule.consolidate_hour, 3)
            self.assertEqual(disk_cfg.language, "zh")
            self.assertIn("custom_local", disk_cfg.provider_presets)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
