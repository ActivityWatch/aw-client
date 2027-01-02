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
    monkeypatch.setattr(client_module, "SingleInstance", lambda name, lockfile: name)
    monkeypatch.setattr(client_module, "get_data_dir", lambda *args: str(tmp_path))
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **kw: None
    )
    monkeypatch.delenv("AW_PROFILE", raising=False)
    # Keep the developer's own ~/.netrc out of the prepared requests.
    netrc = tmp_path / "empty-netrc"
    netrc.write_text("")
    monkeypatch.setenv("NETRC", str(netrc))
    return config


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _response(body: bytes) -> Any:
    response = client_module.req.Response()
    response.status_code = 200
    response._content = body
    return response


def _sent_authorization(client, monkeypatch, method: str = "get") -> Any:
    """Authorization header of the request Requests really prepares and sends."""
    sent: Dict[str, Any] = {}

    def send(session, request, **kwargs):
        sent["headers"] = request.headers
        return _response(b"{}")

    monkeypatch.setattr(client_module.req.Session, "send", send)
    if method == "get":
        client._get("info")
    elif method == "post":
        client._post("buckets/b", {})
    else:
        client._delete("buckets/b")
    return sent["headers"].get("Authorization")


def test_login_is_sent_on_get_post_and_delete(config, monkeypatch):
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "s3cr:et"
    client = ActivityWatchClient("auth-test")
    expected = _basic("alice", "s3cr:et")
    for method in ("get", "post", "delete"):
        assert _sent_authorization(client, monkeypatch, method) == expected


def test_netrc_does_not_replace_the_login(config, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine aw.example.com login other password other-pw\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    client = ActivityWatchClient("auth-test")
    assert _sent_authorization(client, monkeypatch) == _basic("alice", "secret")


@pytest.mark.parametrize(
    "override",
    [{"host": "other.example.com"}, {"port": 5666}],
)
def test_login_is_not_sent_to_an_overridden_server(config, monkeypatch, override):
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    client = ActivityWatchClient("auth-test", **override)
    assert _sent_authorization(client, monkeypatch) is None


def test_login_for_baseurl_is_not_sent_when_host_is_overridden(config, monkeypatch):
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    client = ActivityWatchClient("auth-test", host="aw.example.com", port=443)
    assert _sent_authorization(client, monkeypatch) is None


def test_override_equal_to_configured_server_keeps_login(config, monkeypatch):
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    client = ActivityWatchClient(
        "auth-test",
        host=config["server"]["hostname"],
        port=int(config["server"]["port"]),
    )
    assert _sent_authorization(client, monkeypatch) == _basic("alice", "secret")


def test_no_login_configured_sends_no_header(config, monkeypatch):
    client = ActivityWatchClient("auth-test")
    assert _sent_authorization(client, monkeypatch) is None


def test_empty_password_is_a_password(config, monkeypatch):
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = ""
    client = ActivityWatchClient("auth-test")
    assert _sent_authorization(client, monkeypatch) == _basic("alice", "")


def test_non_ascii_login_is_utf8(config, monkeypatch):
    config["server"]["auth_user"] = "åsa"
    config["server"]["auth_password"] = "lösen"
    client = ActivityWatchClient("auth-test")
    token = _sent_authorization(client, monkeypatch).split(" ", 1)[1]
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


def test_profile_section_carries_its_own_login(config, monkeypatch):
    config["server"]["auth_user"] = "default-user"
    config["server"]["auth_password"] = "default-pw"
    config["server-testing"]["auth_user"] = "testing-user"
    config["server-testing"]["auth_password"] = "testing-pw"
    client = ActivityWatchClient("auth-test", testing=True)
    assert _sent_authorization(client, monkeypatch) == _basic(
        "testing-user", "testing-pw"
    )


def test_plain_http_to_remote_host_warns(config, caplog):
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    config["server"]["hostname"] = "aw.example.com"
    with caplog.at_level(logging.WARNING, logger=client_module.logger.name):
        ActivityWatchClient("auth-test")
    assert "unencrypted" in caplog.text
    caplog.clear()
    config["server"]["hostname"] = "127.0.0.1"
    with caplog.at_level(logging.WARNING, logger=client_module.logger.name):
        ActivityWatchClient("auth-test")
    assert "unencrypted" not in caplog.text
