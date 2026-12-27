"""api_key in [server] reaches a server whose own config this machine cannot read."""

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
    # Keep the developer's own ~/.netrc out of the prepared requests.
    netrc = tmp_path / "netrc"
    netrc.write_text("")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    return config


def _sent_authorization(client, monkeypatch, method: str = "get") -> Any:
    """Authorization header of the request Requests really prepares and sends."""
    sent: Dict[str, Any] = {}

    def send(session, request, **kwargs):
        sent["headers"] = request.headers
        response = client_module.req.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(client_module.req.Session, "send", send)
    if method == "get":
        client._get("info")
    elif method == "post":
        client._post("buckets/b", {})
    else:
        client._delete("buckets/b")
    return sent["headers"].get("Authorization")


def test_key_is_sent_to_a_remote_server(config, monkeypatch):
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["api_key"] = "remote-key"
    client = ActivityWatchClient("key-test")
    for method in ("get", "post", "delete"):
        assert _sent_authorization(client, monkeypatch, method) == "Bearer remote-key"


def test_netrc_does_not_replace_the_key(config, monkeypatch, tmp_path):
    (tmp_path / "netrc").write_text("default login other password other-pw\n")
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["api_key"] = "remote-key"
    client = ActivityWatchClient("key-test")
    assert _sent_authorization(client, monkeypatch) == "Bearer remote-key"


@pytest.mark.parametrize("testing", [False, True])
@pytest.mark.parametrize("override", [{"host": "other.example.com"}, {"port": 5677}])
def test_key_is_not_sent_to_another_server(config, monkeypatch, testing, override):
    section = "server-testing" if testing else "server"
    config[section]["api_key"] = "remote-key"
    client = ActivityWatchClient("key-test", testing=testing, **override)
    assert _sent_authorization(client, monkeypatch) is None


def test_testing_selects_its_own_key(config, monkeypatch):
    config["server"]["api_key"] = "normal-key"
    client = ActivityWatchClient("key-test", testing=True)
    assert _sent_authorization(client, monkeypatch) is None
    config["server-testing"]["api_key"] = "testing-key"
    client = ActivityWatchClient("key-test", testing=True)
    assert _sent_authorization(client, monkeypatch) == "Bearer testing-key"


@pytest.mark.parametrize("key", ["key\nnext-line", "key\rnext-line"])
def test_malformed_key_is_reported_at_construction(config, key):
    config["server"]["api_key"] = key
    with pytest.raises(ValueError, match="api_key") as exc:
        ActivityWatchClient("key-test")
    assert key not in str(exc.value)


def test_overridden_local_server_still_gets_its_own_key(config, monkeypatch):
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **kw: "local-key"
    )
    config["server"]["baseurl"] = "https://aw.example.com"
    config["server"]["api_key"] = "remote-key"
    client = ActivityWatchClient("key-test", host="127.0.0.1", port=5600)
    assert _sent_authorization(client, monkeypatch) == "Bearer local-key"


@pytest.mark.parametrize(
    "configured, expected", [("tunnel-key", "tunnel-key"), ("", "local-key")]
)
def test_configured_key_wins_over_the_local_one(
    config, monkeypatch, configured, expected
):
    monkeypatch.setattr(
        client_module, "load_local_server_api_key", lambda *a, **kw: "local-key"
    )
    config["server"]["api_key"] = configured
    client = ActivityWatchClient("key-test")
    assert _sent_authorization(client, monkeypatch) == f"Bearer {expected}"


def test_key_and_login_together_are_refused(config):
    config["server"]["api_key"] = "remote-key"
    config["server"]["auth_user"] = "alice"
    config["server"]["auth_password"] = "secret"
    with pytest.raises(ValueError, match="one or the other"):
        ActivityWatchClient("key-test")


def test_plain_http_to_remote_host_warns_without_the_key(config, caplog):
    config["server"]["hostname"] = "aw.example.com"
    config["server"]["api_key"] = "remote-key"
    with caplog.at_level(logging.WARNING, logger=client_module.logger.name):
        ActivityWatchClient("key-test")
    assert "api_key is sent unencrypted" in caplog.text
    assert "remote-key" not in caplog.text
