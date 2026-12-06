"""JSON mode must work on LM Studio, which rejects response_format {"type": "json_object"} with HTTP 400."""
from __future__ import annotations

import http.server
import json
import threading

from sentient_core import llm_client


class _LmStudioLikeHandler(http.server.BaseHTTPRequestHandler):
    seen_formats: list = []

    def do_POST(self):  # noqa: N802 - http.server API
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)))
        fmt = body.get("response_format")
        self.__class__.seen_formats.append(fmt)
        if isinstance(fmt, dict) and fmt.get("type") == "json_object":
            payload = json.dumps({"error": "'response_format.type' must be 'json_schema' or 'text'"}).encode()
            self.send_response(400)
        else:
            payload = json.dumps({"choices": [{"message": {"content": '[{"name": "Fargoth"}]'}}]}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def _serve():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LmStudioLikeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/v1"


def _json_call(url: str) -> str:
    return llm_client.call_openai_compatible_api(
        url, "test", "local-model", "Output strictly a JSON array.",
        [{"role": "user", "text": "bios please"}], max_tokens=50, response_mime_type="application/json",
    )


def test_json_mode_falls_back_to_json_schema_and_remembers_it() -> None:
    server, url = _serve()
    _LmStudioLikeHandler.seen_formats = []
    try:
        assert json.loads(_json_call(url)) == [{"name": "Fargoth"}]
        first_round = list(_LmStudioLikeHandler.seen_formats)
        assert first_round[0] == {"type": "json_object"}
        assert first_round[1]["type"] == "json_schema"

        # The next call goes straight to the style that worked: one request, no 400.
        _LmStudioLikeHandler.seen_formats = []
        assert json.loads(_json_call(url)) == [{"name": "Fargoth"}]
        assert [f["type"] for f in _LmStudioLikeHandler.seen_formats] == ["json_schema"]
    finally:
        server.shutdown()
        llm_client._json_style_by_url.clear()


def test_plain_text_calls_never_send_response_format() -> None:
    server, url = _serve()
    _LmStudioLikeHandler.seen_formats = []
    try:
        llm_client.call_openai_compatible_api(
            url, "test", "local-model", "Talk.", [{"role": "user", "text": "hi"}], max_tokens=20,
        )
        assert _LmStudioLikeHandler.seen_formats == [None]
    finally:
        server.shutdown()
