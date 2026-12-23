import json
from typing import Any, Dict, List

import httpx
import pytest

from nyan.client import TelegramClient

PHOTO_URLS = ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"]


@pytest.fixture
def client(tmp_path: Any, monkeypatch: Any) -> TelegramClient:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID_MAIN", "-1001")
    config_path = tmp_path / "client_config.json"
    config_path.write_text(json.dumps({"issues": [{"name": "main"}]}))
    monkeypatch.setattr(TelegramClient, "update_discussion_mapping", lambda *_: None)
    return TelegramClient(str(config_path))


def mock_transport(client: TelegramClient) -> List[httpx.Request]:
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        requests.append(request)
        result: Dict[str, Any] = {"message_id": 7}
        if request.url.path.endswith("sendMediaGroup"):
            return httpx.Response(200, json={"ok": True, "result": [result]})
        return httpx.Response(200, json={"ok": True, "result": result})

    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    return requests


def test_single_photo_uploaded_from_cache(client: TelegramClient) -> None:
    requests = mock_transport(client)
    contents = {PHOTO_URLS[0]: (b"jpeg-bytes", "image/jpeg")}
    message = client.send_message(
        "text", "main", photos=PHOTO_URLS[:1], photo_contents=contents
    )
    assert message is not None and message.message_id == 7
    body = requests[0].content
    assert requests[0].headers["content-type"].startswith("multipart/form-data")
    assert b'name="photo"; filename="photo"' in body
    assert b"jpeg-bytes" in body
    assert PHOTO_URLS[0].encode() not in body


def test_single_photo_without_cache_sends_url(client: TelegramClient) -> None:
    requests = mock_transport(client)
    client.send_message("text", "main", photos=PHOTO_URLS[:1])
    assert requests[0].headers["content-type"] == "application/x-www-form-urlencoded"
    assert httpx.QueryParams(requests[0].content.decode())["photo"] == PHOTO_URLS[0]


def test_media_group_mixes_uploads_and_urls(client: TelegramClient) -> None:
    requests = mock_transport(client)
    contents = {PHOTO_URLS[0]: (b"jpeg-bytes", "image/jpeg")}
    client.send_message("text", "main", photos=PHOTO_URLS, photo_contents=contents)
    body = requests[0].content.decode("latin-1")
    media_part = body.split('name="media"')[1].split("\r\n\r\n", 1)[1].split("\r\n--")[0]
    media = json.loads(media_part)
    assert [m["media"] for m in media] == ["attach://photo0", PHOTO_URLS[1]]
    assert 'name="photo0"; filename="photo0"' in body
