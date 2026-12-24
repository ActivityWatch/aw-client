"""auth_user/auth_password in [server] send a login with every request."""

import base64
import logging
from typing import Any, Dict

import pytest
import tomlkit

from aw_client import ActivityWatchClient
from aw_client import client as client_module
from aw_client.config import default_config


@pytest.fixture
def config(monkeypatch, tmp_path):
    config = tomlkit.parse(default_config)
    monkeypatch.setattr(client_module, "load_config", lambda: config)
    monkeypatch.setattr(client_module, "SingleInstance", lambda name: name)
    monkeypatch.setattr(client_module, "get_data_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **kw: None
    )
    monkeypatch.delenv("AW_PROFILE", raising=False)
    return config


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _response(body: bytes) -> Any:
    response = client_module.req.Response()
    response.status_code = 200
    response._content = body
    return response


def test_login_is_sent_on_get_post_and_delete(config, monkeypatch):
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "s3cr:et"
    sent: Dict[str, Any] = {}

    def fake(method):
        def call(url, **kwargs):
            sent[method] = kwargs["headers"]
            return _response(b"{}")

        return call

    for method in ("get", "post", "delete"):
        monkeypatch.setattr(client_module.req, method, fake(method))
    client = ActivityWatchClient("auth-test")
    client._get("info")
    client._post("buckets/b", {})
    client._delete("buckets/b")
    expected = _basic("alice", "s3cr:et")
    assert {m: h["Authorization"] for m, h in sent.items()} == {
        "get": expected,
        "post": expected,
        "delete": expected,
    }
    assert sent["post"]["Content-type"] == "application/json"


def test_no_login_configured_sends_no_header(config):
    assert ActivityWatchClient("auth-test")._headers() == {}


def test_empty_password_is_a_password(config):
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = ""
    client = ActivityWatchClient("auth-test")
    assert client._headers()["Authorization"] == _basic("alice", "")


def test_non_ascii_login_is_utf8(config):
    config["server"]["auth_user"] = "åsa"
    config["server"]["auth_password"] = "lösen"
    client = ActivityWatchClient("auth-test")
    token = client._headers()["Authorization"].split(" ", 1)[1]
    assert base64.b64decode(token).decode("utf-8") == "åsa:lösen"


@pytest.mark.parametrize(
    "settings",
    [
        {"auth_user": "alice"},
        {"auth_password": "secret"},
        {"auth_user": "", "auth_password": "secret"},
        {"auth_user": "al:ice", "auth_password": "secret"},
    ],
)
def test_incomplete_or_invalid_login_is_refused(config, settings):
    config["server"].update(settings)
    with pytest.raises(ValueError):
        ActivityWatchClient("auth-test")


def test_login_and_api_key_together_are_refused(config, monkeypatch):
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **kw: "key"
    )
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    with pytest.raises(ValueError, match="API key"):
        ActivityWatchClient("auth-test")


def test_profile_section_carries_its_own_login(config):
    config["server"]["auth_user"] = "default-user"
    config["server"]["auth_password"] = "default-pw"
    config["server-testing"]["auth_user"] = "testing-user"
    config["server-testing"]["auth_password"] = "testing-pw"
    client = ActivityWatchClient("auth-test", testing=True)
    assert client._headers()["Authorization"] == _basic("testing-user", "testing-pw")


def test_plain_http_to_remote_host_warns(config, caplog):
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    with caplog.at_level(logging.WARNING, logger=client_module.logger.name):
        ActivityWatchClient("auth-test", host="aw.example.com")
    assert "unencrypted" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=client_module.logger.name):
        ActivityWatchClient("auth-test", host="127.0.0.1")
    assert "unencrypted" not in caplog.text
