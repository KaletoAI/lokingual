"""GUI tests for resolving bare provider URLs (/v1) in Settings."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PySide6.QtWidgets import QMessageBox

from lokingual.core.config import Config
from lokingual.gui.settings_dialog import ProbeResultDialog, SettingsDialog


class GuiSwapHandler(BaseHTTPRequestHandler):
    routes_get: dict = {}
    routes_post: dict = {}
    threads: list = []

    def do_GET(self):
        self.threads.append(threading.current_thread())
        status, body = self.routes_get.get(self.path, (404, {"error": "not found"}))
        self._send(status, body)

    def do_POST(self):
        self.threads.append(threading.current_thread())
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        _ = json.loads(raw)
        status, body = self.routes_post.get(self.path, (404, {"error": "not found"}))
        self._send(status, body)

    def _send(self, status, body):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def swap_server():
    GuiSwapHandler.routes_get = {
        "/models": (200, {"object": "list", "data": [{"id": "qwen3-32b"}]}),
        "/v1/models": (
            200,
            {"object": "list", "data": [{"id": "qwen3-32b", "context_length": 32768}]},
        ),
    }
    GuiSwapHandler.routes_post = {
        "/v1/chat/completions": (
            200,
            {
                "choices": [{"message": {"content": "0\tDer Kolonist winkte dem Händler zu und lächelte."}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12,
                          "completion_tokens_details": {"reasoning_tokens": 0}},
            },
        ),
    }
    GuiSwapHandler.threads = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), GuiSwapHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    thread.join(5)


@pytest.fixture
def no_boxes(monkeypatch):
    shown = []
    for name in ("warning", "critical", "question", "information"):
        monkeypatch.setattr(QMessageBox, name,
                            lambda *a, _n=name, **k: shown.append((_n, a)) or QMessageBox.StandardButton.No)
    return shown


def test_settings_load_models_resolves_bare_url_updates_form_and_caches_under_v1(
    qtbot, cfg, swap_server, no_boxes
):
    cfg["providers"] = {"swap": {"url": swap_server, "model": ""}}
    cfg["default_provider"] = "swap"
    cfg.save()

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    assert tab.url_edit.text() == swap_server
    assert not tab.form_dirty()

    tab.load_models_btn.click()
    qtbot.waitUntil(lambda: not tab.is_loading_models(), timeout=5000)

    expected_v1 = f"{swap_server}/v1"
    expected_note = f"Added /v1 to the URL: the server's API is at {expected_v1}."
    # Resolved in background thread, never on the GUI thread
    assert GuiSwapHandler.threads and threading.main_thread() not in GuiSwapHandler.threads
    # url_edit updated as an unapplied form change
    assert tab.url_edit.text() == expected_v1
    assert tab.form_dirty()
    assert tab.providers["swap"]["url"] == swap_server
    # Model list cached under the new /v1 URL
    assert expected_v1 in tab._loaded_models and swap_server not in tab._loaded_models
    assert tab.model_picker.items() == ["qwen3-32b"]
    # Note shown in the form's status label with semantic role
    assert expected_note in tab.models_status.text()
    assert not tab.models_status.isHidden()
    assert tab.models_status.property("role") in ("muted", "warning")
    assert not no_boxes

    # Accepting applies and saves the updated URL
    tab.choose_model("qwen3-32b")
    dlg.accept()
    saved = Config(cfg.path)["providers"]["swap"]
    assert saved["url"] == expected_v1
    assert saved["model"] == "qwen3-32b"


def test_settings_test_reasoning_resolves_bare_url_and_succeeds(
    qtbot, cfg, swap_server, no_boxes, monkeypatch
):
    cfg["providers"] = {"swap": {"url": swap_server, "model": "qwen3-32b"}}
    cfg["default_provider"] = "swap"
    cfg.save()

    dlg = SettingsDialog(cfg)
    qtbot.addWidget(dlg)
    tab = dlg.providers_tab
    shown = []
    monkeypatch.setattr(tab, "confirm_probe", lambda model, est: True)
    monkeypatch.setattr(tab, "show_probe_result", lambda r: shown.append(ProbeResultDialog(r, tab)))

    assert tab.test_reasoning()
    qtbot.waitUntil(lambda: not tab.is_testing(), timeout=10000)

    expected_v1 = f"{swap_server}/v1"
    expected_note = f"Added /v1 to the URL: the server's API is at {expected_v1}."
    assert GuiSwapHandler.threads and threading.main_thread() not in GuiSwapHandler.threads
    assert tab.last_probe is not None and tab.last_probe.baseline.ok
    assert shown
    # url_edit holds the resolved URL as an unapplied form edit, with note shown
    assert tab.url_edit.text() == expected_v1
    assert tab.form_dirty()
    assert tab.providers["swap"]["url"] == swap_server
    assert expected_note in tab.models_status.text()
    assert not tab.models_status.isHidden()
    assert tab.models_status.property("role") in ("muted", "warning")
    assert not no_boxes

    # Pressing OK persists both the resolved /v1 URL and the reasoning test
    dlg.accept()
    saved = Config(cfg.path)["providers"]["swap"]
    assert saved["url"] == expected_v1
    assert saved["reasoning"]["model"] == "qwen3-32b"
