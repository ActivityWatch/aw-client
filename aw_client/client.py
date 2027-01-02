import base64
import functools
import hashlib
import inspect
import ipaddress
import json
import logging
import math
import os
import socket
import sqlite3
import threading
import warnings
from collections import deque, namedtuple
from contextlib import contextmanager
from datetime import datetime
from time import monotonic, sleep
from typing import (
    cast,
    Any,
    Callable,
    Deque,  # noqa: F401 - used by the legacy type comment below
    Dict,
    List,
    Optional,
    Tuple,
    Union,
)
from urllib.parse import quote, urlsplit

try:  # POSIX advisory locking; absent on Windows.
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None  # type: ignore[assignment]

# Typed as Any: typeshed only declares flock/LOCK_* on POSIX, so a direct
# attribute access fails mypy when checking on Windows. The runtime path is
# guarded by the None check below.
fcntl: Any = _fcntl

import persistqueue
import requests as req
from aw_core.dirs import get_data_dir
from aw_core.models import Event
from aw_transform.heartbeats import heartbeat_merge

from .config import load_config, load_local_server_api_key, shipped_commit_interval
from .profile import (
    DEFAULT_PROFILE,
    export_profile,
    is_testing,
    profile_from_env,
    profile_suffix,
    resolve_profile,
)
from .singleinstance import SingleInstance, get_lockfile

# Per-bucket cap on heartbeats held in memory while queue writes fail (e.g. disk full)
_MAX_UNQUEUED_HEARTBEATS = 1000
# Default commit interval while the server is away. Every commit becomes one
# queued request that is replayed when the server returns, so committing every
# few seconds turns days away into hours of catching up. This is also the most a
# watcher loses when it is stopped without disconnect() (e.g. SIGTERM), so keep
# it short.
_OFFLINE_COMMIT_INTERVAL = 60.0

# FIXME: This line is probably badly placed
logging.getLogger("requests").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _log_request_exception(e: req.RequestException):
    logger.warning(str(e))
    try:
        d = e.response.json() if e.response else None
        logger.warning(f"Error message received: {d}")
    except json.JSONDecodeError:
        pass


# Explicit None entries override proxies from the environment (HTTP_PROXY,
# HTTPS_PROXY, ALL_PROXY) for a single request, see requests' merge_setting.
_NO_PROXIES: Dict[str, Any] = {"http": None, "https": None, "all": None}


def _is_loopback_host(host: str) -> bool:
    """True if ``host`` names the local machine (localhost, 127.0.0.0/8, ::1)."""
    host = str(host).strip("[]").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _BasicAuth(req.auth.AuthBase):
    """Send a fixed ``Authorization: Basic`` value.

    Passed as ``auth=`` so Requests does not replace it with a ``~/.netrc``
    entry for the same host, which it does for a header set by hand.
    """

    def __init__(self, value: str):
        self.value = value

    def __call__(self, r):
        r.headers["Authorization"] = self.value
        return r


def _basic_auth_header(server_config: Any) -> Optional[str]:
    """``Authorization`` value for ``auth_user``/``auth_password``, or None if unset.

    For a server behind a reverse proxy that asks for a login (nginx
    ``auth_basic``). An empty password is a password; a missing one is an error.
    """
    user = server_config.get("auth_user")
    password = server_config.get("auth_password")
    if user is None and password is None:
        return None
    if not user or password is None:
        raise ValueError("auth_user and auth_password must be set together")
    user, password = str(user), str(password)
    if ":" in user:
        raise ValueError("auth_user must not contain ':'")
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return f"Basic {token}"


def _queue_destination(address: str) -> Tuple[str, str, int, str]:
    """Canonical HTTP destination, without credentials or filename-unsafe text.

    Do not resolve DNS or merge different loopback names: those can route to
    different virtual hosts. Preserve path case and escaping for proxy routes.
    """
    destination = urlsplit(address)
    host = (destination.hostname or "").lower()
    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        # A DNS hostname has no IP spelling to compress; keep its lowercase form.
        pass
    port = destination.port
    if port is None:
        port = 443 if destination.scheme == "https" else 80
    return destination.scheme.lower(), host, port, destination.path.rstrip("/")


def _default_owned_marker(legacy_path: str) -> str:
    return legacy_path + ".default-owned"


@contextmanager
def _legacy_queue_lock(legacy_path: str):
    """Serialize adoption against the default client's ownership claim.

    Without this, claiming the marker and adopting the directory are a
    check-then-act race: a non-default client could pass the marker check just
    before the default client creates the marker and opens the queue, then
    rename a live SQLite directory out from under that open connection.
    Advisory ``flock`` is POSIX-only; on Windows both sides still write the
    marker before opening, which leaves only a microsecond-wide window.
    """
    if fcntl is None:
        yield
        return
    fd = os.open(legacy_path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _adopt_legacy_queue(legacy_path: str, destination_path: str) -> None:
    """Hand an unbound pre-upgrade queue to the first non-default destination.

    Before destination-bound queues every destination shared the legacy queue,
    so a client pointed at a custom host/port/profile server had its backlog
    there. Rename (atomic, no copy) it to that destination's queue once, so a
    backlog is neither stranded nor replayed to two servers. The default local
    destination keeps the legacy path itself and never reaches this.

    Once the default destination has opened the legacy path it is that
    destination's live queue, not a pre-upgrade backlog, and it is marked as
    such: never adopt a marked queue, or its pending local heartbeats would
    be sent to another server. The check and rename run under the same lock the
    default client takes while marking, so a live queue is never renamed.
    """
    with _legacy_queue_lock(legacy_path):
        if (
            not os.path.isdir(legacy_path)
            or os.path.exists(destination_path)
            or os.path.exists(_default_owned_marker(legacy_path))
        ):
            return
        _rename_legacy_queue(legacy_path, destination_path)


def _rename_legacy_queue(legacy_path: str, destination_path: str) -> None:
    try:
        os.rename(legacy_path, destination_path)
    except OSError as e:
        logger.warning(
            "Could not adopt legacy queue %s for this server (%s); "
            "pending heartbeats stay in the legacy queue",
            legacy_path,
            e,
        )
    else:
        logger.info(
            "Adopted legacy heartbeat queue %s for this server destination",
            legacy_path,
        )


def _dt_is_tzaware(dt: datetime) -> bool:
    return dt.tzinfo is not None and dt.tzinfo.utcoffset(dt) is not None


def always_raise_for_request_errors(f: Callable[..., req.Response]):
    @functools.wraps(f)
    def g(*args, **kwargs):
        r = f(*args, **kwargs)
        try:
            r.raise_for_status()
        except req.RequestException as e:
            _log_request_exception(e)
            raise e
        return r

    return g


# Seconds without an answer after which a watcher gives up on a request and
# tries again later, so that it can't hang on a server that went silent.
DEFAULT_WATCHER_TIMEOUT = 10.0


def _accepts_timeout(post: Callable[..., Any]) -> bool:
    """Whether ``post`` takes a ``timeout`` keyword (a subclass may predate it)."""
    try:
        params = inspect.signature(post).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD
        or (p.name == "timeout" and p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD))
        for p in params
    )


def _bucket_path(bucket_id: str) -> str:
    """The bucket's part of an address. Its name ends in the computer's, e.g. "Mac #2"."""
    return "buckets/" + quote(bucket_id, safe="")


def _callers_limit(timeout: Optional[float]) -> Dict[str, Any]:
    """The caller's limit, passed on only when there is one."""
    return {} if timeout is None else {"timeout": timeout}


class ActivityWatchClient:
    def __init__(
        self,
        client_name: str = "unknown",
        testing=False,
        host=None,
        port=None,
        protocol="http",
        profile: Optional[str] = None,
        request_timeout: Optional[float] = None,
    ) -> None:
        """
        A handy wrapper around the aw-server REST API. The recommended way of interacting with the server.

        Can be used with a `with`-statement as an alternative to manually calling connect and disconnect in a try-finally clause.

        :Example:

        .. literalinclude:: examples/client.py
            :lines: 7-

        ``profile`` selects an isolated instance (config, port, queue file).
        ``testing=True`` is the compat shim for ``profile="testing"``. If
        neither is set, ``AW_PROFILE`` from the launcher is used.
        """
        if profile is not None or testing:
            resolved = resolve_profile(profile, testing)
        else:
            resolved = profile_from_env(False)
        export_profile(resolved)
        self.profile = resolved
        self.testing = is_testing(resolved)

        # Limit for every request; None limits only what a watcher waits for.
        self.request_timeout = (
            None if request_timeout is None else self._validate_timeout(request_timeout)
        )
        self.client_name = client_name
        self.client_hostname = socket.gethostname()

        _config = load_config()
        # Profiles isolate their own configuration directory, so a named profile
        # reads [server] from its own aw-client.toml. The suffixed keys remain
        # for legacy shared-root layouts such as [server-testing].
        server_key = "server" if resolved == DEFAULT_PROFILE else f"server-{resolved}"
        client_key = "client" if resolved == DEFAULT_PROFILE else f"client-{resolved}"
        if server_key not in _config:
            server_key = "server"
        if client_key not in _config:
            client_key = "client"
        server_config = _config[server_key]
        client_config = _config[client_key]

        baseurl = server_config.get("baseurl")
        use_baseurl = bool(baseurl) and host is None and port is None
        if use_baseurl:
            try:
                destination = urlsplit(baseurl)
                if (
                    destination.scheme not in {"http", "https"}
                    or not destination.hostname
                    or destination.username is not None
                    or destination.password is not None
                    or destination.query
                    or destination.fragment
                ):
                    raise ValueError("Unsupported URL")
                server_host = destination.hostname
                server_port = destination.port
                if server_port is None:
                    server_port = 443 if destination.scheme == "https" else 80
            except ValueError as e:
                raise ValueError(
                    "server baseurl must be an HTTP(S) URL without credentials, "
                    "query or fragment"
                ) from e
            self.server_address = baseurl.rstrip("/")
        else:
            server_host = host or server_config.get(
                "hostname", _config["server"]["hostname"]
            )
            server_port = port or server_config.get("port", _config["server"]["port"])
            self.server_address = f"{protocol}://{server_host}:{server_port}"
        self.server_api_key = load_local_server_api_key(
            str(server_host), server_port, profile=resolved
        )
        self._basic_auth = _basic_auth_header(server_config)
        if self._basic_auth:
            # The login belongs to the server configured next to it. A host or
            # port given by the caller can select another server, which must
            # not receive the password.
            if baseurl:
                login_for_destination = use_baseurl
            else:
                login_for_destination = str(server_host) == str(
                    server_config.get("hostname", _config["server"]["hostname"])
                ) and str(server_port) == str(
                    server_config.get("port", _config["server"]["port"])
                )
            if not login_for_destination:
                logger.warning(
                    "Not sending the auth_user/auth_password from aw-client.toml "
                    "to %s: it is for the configured server, not this one",
                    self.server_address,
                )
                self._basic_auth = None
        if self._basic_auth and self.server_api_key:
            # Both go in the Authorization header, so only one can be sent.
            raise ValueError(
                "auth_user/auth_password are set, but the server at "
                f"{server_host}:{server_port} has an API key: use one or the other"
            )
        if (
            self._basic_auth
            and urlsplit(self.server_address).scheme != "https"
            and not _is_loopback_host(server_host)
        ):
            logger.warning(
                "auth_password is sent unencrypted over http to %s; use an https baseurl",
                server_host,
            )
        # A local server must never be reached through a system proxy: NO_PROXY
        # often lists "localhost" but not "127.0.0.1", which sends every request
        # to the proxy and fails (#41). Remote servers keep honoring the env.
        self._proxies = _NO_PROXIES if _is_loopback_host(server_host) else None

        instance_name = f"{self.client_name}-at-{server_host}-on-{server_port}"
        if use_baseurl:
            # A URL can contain filename-unsafe IPv6/path characters, and two
            # reverse-proxy prefixes may identify different server instances.
            url_id = hashlib.sha256(self.server_address.encode()).hexdigest()
            instance_name = f"{self.client_name}-at-url-{url_id}"
        # Claimed by the first call that reports something, see _claim_name.
        # The path is fixed here: another client may switch the profile before that.
        self._instance_name = instance_name
        self._lockfile = get_lockfile(instance_name)
        self.instance: Optional[SingleInstance] = None
        self._claiming = threading.Lock()

        self.commit_interval = client_config["commit_interval"]
        # The longer offline interval replaces only the shipped default. A
        # commit_interval set in aw-client.toml (e.g. 0, to lose nothing on a
        # kill) is kept while the server is away too.
        self._shipped_commit_interval = shipped_commit_interval(client_key)

        self.request_queue = RequestQueue(self)
        # Dict of each last heartbeat in each bucket
        self.last_heartbeat = {}  # type: Dict[str, Event]
        self._heartbeat_endpoints = {}  # type: Dict[str, str]
        # Committed heartbeats whose queue write failed, retried in order before the next commit.
        # Bounded so a sustained failure can't grow memory without limit; the oldest are dropped.
        self._unqueued_heartbeats = {}  # type: Dict[str, Deque[Tuple[str, dict]]]
        self._dropped_heartbeats = {}  # type: Dict[str, int]
        self._warned_queue_before_connect = False

    def _claim_name(self) -> None:
        """Exit if another process already reports under this client's name.

        Two copies of a watcher would fill the same buckets and share one queue
        file. A client that only reads can't do harm, so it never gets here, and
        a script may run twice at the same time.
        """
        # One at a time: a second lock on the same file would succeed in this
        # process, and closing it would release the first one too.
        with self._claiming:
            if self.instance is not None:
                return
            self.instance = SingleInstance(self._instance_name, self._lockfile)

    #
    #   Get/Post base requests
    #

    @staticmethod
    def _validate_timeout(timeout: float) -> float:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("HTTP timeout must be finite and greater than zero")
        return timeout

    def _http_timeout(self, timeout: Optional[float]) -> Optional[float]:
        """The caller's limit, or else the client's, which may be none at all."""
        return (
            self.request_timeout if timeout is None else self._validate_timeout(timeout)
        )

    @property
    def _watcher_timeout(self) -> float:
        """Limit for what a watcher waits for: heartbeats, buckets and get_info."""
        if self.request_timeout is None:
            return DEFAULT_WATCHER_TIMEOUT
        return self.request_timeout

    def _watcher_post(self, endpoint: str, data: Union[List[Any], Dict[str, Any]]):
        """POST for a watcher, limited by ``_watcher_timeout``.

        A subclass may override ``_post`` with the older signature, which has
        no ``timeout`` parameter; it is called the way it always was.
        """
        if _accepts_timeout(self._post):
            return self._post(endpoint, data, timeout=self._watcher_timeout)
        return self._post(endpoint, data)

    def _url(self, endpoint: str):
        return f"{self.server_address}/api/0/{endpoint}"

    def _headers(self, headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        request_headers = dict(headers or {})
        if self.server_api_key:
            request_headers.setdefault("Authorization", f"Bearer {self.server_api_key}")
        return request_headers

    def _auth(self) -> Optional[req.auth.AuthBase]:
        if self._basic_auth and not self.server_api_key:
            return _BasicAuth(self._basic_auth)
        return None

    @always_raise_for_request_errors
    def _get(
        self,
        endpoint: str,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
    ) -> req.Response:
        return req.get(
            self._url(endpoint),
            params=params,
            headers=self._headers(),
            proxies=self._proxies,
            auth=self._auth(),
            timeout=self._http_timeout(timeout),
        )

    @always_raise_for_request_errors
    def _post(
        self,
        endpoint: str,
        data: Union[List[Any], Dict[str, Any]],
        params: Optional[dict] = None,
        *,
        timeout: Optional[float] = None,
    ) -> req.Response:
        headers = self._headers(
            {"Content-type": "application/json", "charset": "utf-8"}
        )
        return req.post(
            self._url(endpoint),
            data=bytes(json.dumps(data), "utf8"),
            headers=headers,
            params=params,
            proxies=self._proxies,
            auth=self._auth(),
            timeout=self._http_timeout(timeout),
        )

    @always_raise_for_request_errors
    def _delete(
        self, endpoint: str, data: Any = None, *, timeout: Optional[float] = None
    ) -> req.Response:
        if data is None:
            data = {}
        headers = self._headers({"Content-type": "application/json"})
        return req.delete(
            self._url(endpoint),
            data=json.dumps(data),
            headers=headers,
            proxies=self._proxies,
            auth=self._auth(),
            timeout=self._http_timeout(timeout),
        )

    def get_info(self, timeout: Optional[float] = None):
        """Returns a dict currently containing the keys 'hostname' and 'testing'."""
        endpoint = "info"
        if timeout is None:
            timeout = self._watcher_timeout
        return self._get(endpoint, timeout=timeout).json()

    #
    #   Event get/post requests
    #

    def get_event(
        self,
        bucket_id: str,
        event_id: int,
    ) -> Optional[Event]:
        endpoint = f"{_bucket_path(bucket_id)}/events/{event_id}"
        try:
            event = self._get(endpoint).json()
            return Event(**event)
        except req.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            else:
                raise

    def get_events(
        self,
        bucket_id: str,
        limit: int = -1,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> List[Event]:
        endpoint = f"{_bucket_path(bucket_id)}/events"

        params = dict()  # type: Dict[str, str]
        if limit is not None:
            params["limit"] = str(limit)
        if start is not None:
            params["start"] = start.isoformat()
        if end is not None:
            params["end"] = end.isoformat()

        events = self._get(endpoint, params=params).json()
        return [Event(**event) for event in events]

    def insert_event(self, bucket_id: str, event: Event) -> Optional[Event]:
        self._claim_name()
        endpoint = f"{_bucket_path(bucket_id)}/events"
        data = [event.to_json_dict()]
        response = self._post(endpoint, data)
        if response.json():
            return Event(**response.json()[0])
        return None

    def insert_events(
        self, bucket_id: str, events: List[Event]
    ) -> Optional[List[Event]]:
        self._claim_name()
        endpoint = f"{_bucket_path(bucket_id)}/events"
        data = [event.to_json_dict() for event in events]
        response = self._post(endpoint, data)
        if response.json():
            return [Event(**e) for e in response.json()]
        return None

    def delete_event(self, bucket_id: str, event_id: int) -> None:
        endpoint = f"{_bucket_path(bucket_id)}/events/{event_id}"
        self._delete(endpoint)

    def delete_events(self, bucket_id: str, event_ids: List[int]) -> int:
        """
        Deletes many events in one request.

        Unknown and duplicate ids are ignored. Returns the number of events
        that existed and were deleted.
        """
        endpoint = f"{_bucket_path(bucket_id)}/events/delete"
        return int(self._post(endpoint, {"ids": list(event_ids)}).json())

    def get_eventcount(
        self,
        bucket_id: str,
        limit: int = -1,  # has no effect, kept so that existing calls go on working
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> int:
        endpoint = f"{_bucket_path(bucket_id)}/events/count"

        params = dict()  # type: Dict[str, str]
        if start is not None:
            params["start"] = start.isoformat()
        if end is not None:
            params["end"] = end.isoformat()

        response = self._get(endpoint, params=params)
        return int(response.text)

    def heartbeat(
        self,
        bucket_id: str,
        event: Event,
        pulsetime: float,
        queued: bool = False,
        commit_interval: Optional[float] = None,
    ) -> None:
        """
        Args:
            bucket_id: The bucket_id of the bucket to send the heartbeat to
            event: The actual heartbeat event
            pulsetime: The maximum amount of time in seconds since the last heartbeat to be merged with the previous heartbeat in aw-server
            queued: Use the aw-client queue feature to queue events if client loses connection with the server
            commit_interval: Override default pre-merge commit interval

        NOTE: This endpoint can use the failed requests retry queue.
              This makes the request itself non-blocking and therefore
              the function will in that case always returns None.
        """

        self._claim_name()
        endpoint = f"{_bucket_path(bucket_id)}/heartbeat?pulsetime={pulsetime}"
        # 0 means "commit every merged heartbeat"; only None selects the default.
        _commit_interval = (
            commit_interval if commit_interval is not None else self.commit_interval
        )
        if (
            queued
            and commit_interval is None
            and self.commit_interval == self._shipped_commit_interval
            and self.request_queue.server_away
        ):
            _commit_interval = max(_commit_interval, _OFFLINE_COMMIT_INTERVAL)

        if queued:
            self._warn_queue_before_connect()
            # Pre-merge heartbeats
            if bucket_id not in self.last_heartbeat:
                self.last_heartbeat[bucket_id] = event
                self._heartbeat_endpoints[bucket_id] = endpoint
                return None

            last_heartbeat = self.last_heartbeat[bucket_id]

            merge = heartbeat_merge(last_heartbeat, event, pulsetime)

            if merge:
                # If last_heartbeat becomes longer than commit_interval
                # then commit, else cache merged.
                diff = (last_heartbeat.duration).total_seconds()
                if diff >= _commit_interval:
                    data = merge.to_json_dict()
                    if self._queue_heartbeat(bucket_id, endpoint, data):
                        self.last_heartbeat[bucket_id] = event
                    else:
                        # Keep the merged interval pending; the next heartbeat retries it.
                        self.last_heartbeat[bucket_id] = merge
                else:
                    self.last_heartbeat[bucket_id] = merge
            else:
                data = last_heartbeat.to_json_dict()
                previous_endpoint = self._heartbeat_endpoints[bucket_id]
                if not self._queue_heartbeat(bucket_id, previous_endpoint, data):
                    # Can't merge with the new event, so hold the old one for retry.
                    unqueued = self._unqueued_heartbeats.setdefault(
                        bucket_id, deque(maxlen=_MAX_UNQUEUED_HEARTBEATS)
                    )
                    if len(unqueued) == unqueued.maxlen:
                        dropped = self._dropped_heartbeats.get(bucket_id, 0)
                        if not dropped:
                            logger.warning(
                                f"Unqueued heartbeat buffer for {bucket_id} is full, dropping oldest heartbeats"
                            )
                        self._dropped_heartbeats[bucket_id] = dropped + 1
                    unqueued.append((previous_endpoint, data))
                self.last_heartbeat[bucket_id] = event
            self._heartbeat_endpoints[bucket_id] = endpoint
        else:
            self._post(endpoint, event.to_json_dict())

    def _queue_heartbeat(self, bucket_id: str, endpoint: str, data: dict) -> bool:
        """Queue a heartbeat after any earlier ones that failed to queue, preserving order."""
        unqueued = self._unqueued_heartbeats.get(bucket_id, deque())
        while unqueued:
            if not self.request_queue.add_request(*unqueued[0]):
                return False
            unqueued.popleft()
        dropped = self._dropped_heartbeats.pop(bucket_id, 0)
        if dropped:
            logger.warning(
                f"Dropped {dropped} heartbeats for {bucket_id} while the queue was unwritable"
            )
        return self.request_queue.add_request(endpoint, data)

    #
    #   Bucket get/post requests
    #

    def get_buckets(self) -> dict:
        return self._get("buckets/").json()

    def create_bucket(self, bucket_id: str, event_type: str, queued=False):
        self._claim_name()
        if queued:
            self._warn_queue_before_connect()
            self.request_queue.register_bucket(bucket_id, event_type)
        else:
            endpoint = _bucket_path(bucket_id)
            data = {
                "client": self.client_name,
                "hostname": self.client_hostname,
                "type": event_type,
            }
            self._watcher_post(endpoint, data)

    def delete_bucket(self, bucket_id: str, force: bool = False):
        """Delete a bucket and all its events.

        ``force`` is kept for compatibility. It sends ``?force=1``, which
        aw-server-rust and current aw-server (Python) accept and ignore.
        Only older aw-server (Python) releases outside testing mode needed it
        and rejected the delete with 401 without it.
        """
        self._delete(_bucket_path(bucket_id) + ("?force=1" if force else ""))
        # Otherwise the next reconnect would create it again.
        queue = self.request_queue
        queue._registered_buckets = [
            b for b in queue._registered_buckets if b.id != bucket_id
        ]

    # @deprecated
    def setup_bucket(self, bucket_id: str, event_type: str):
        self.create_bucket(bucket_id, event_type, queued=True)

    # Import & export

    def export_all(self, *, timeout: Optional[float] = None) -> dict:
        return self._get("export", **_callers_limit(timeout)).json()

    def export_bucket(self, bucket_id, *, timeout: Optional[float] = None) -> dict:
        endpoint = f"{_bucket_path(bucket_id)}/export"
        return self._get(endpoint, **_callers_limit(timeout)).json()

    def import_bucket(self, bucket: dict, *, timeout: Optional[float] = None) -> None:
        endpoint = "import"
        data = {"buckets": {bucket["id"]: bucket}}
        self._post(endpoint, data, **_callers_limit(timeout))

    #
    #   Query (server-side transformation)
    #

    def query(
        self,
        query: str,
        timeperiods: List[Tuple[datetime, datetime]],
        name: Optional[str] = None,
        cache: Optional[bool] = None,
        *,
        timeout: Optional[float] = None,
    ) -> List[Any]:
        endpoint = "query/"
        params = {}  # type: Dict[str, Any]
        if cache is not None:
            # Send only when the caller chose; absent means the server default
            # (cache on). Both servers accept boolean query strings; Rust does
            # not accept 0/1.
            params["cache"] = str(cache).lower()
        if cache:
            if not name:
                raise Exception(
                    "You are not allowed to do caching without a query name"
                )
            params["name"] = name

        # Check that datetimes have timezone information
        for start, stop in timeperiods:
            try:
                assert _dt_is_tzaware(start)
                assert _dt_is_tzaware(stop)
            except AssertionError:
                raise ValueError("start/stop needs to have a timezone set") from None

        data = {
            "timeperiods": [
                "/".join([start.isoformat(), end.isoformat()])
                for start, end in timeperiods
            ],
            "query": query.split("\n"),
        }
        response = self._post(endpoint, data, params=params, **_callers_limit(timeout))
        return response.json()

    #
    # Settings
    #

    def get_setting(self, key: Optional[str] = None) -> dict:
        if key:
            return self._get(f"settings/{key}").json()
        else:
            return self._get("settings").json()

    def set_setting(self, key: str, value: str) -> None:
        self._post(f"settings/{key}", value)

    #
    #   Connect and disconnect
    #

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()

    def connect(self):
        self._claim_name()
        if not self.request_queue.is_alive():
            self.request_queue.start()

    def disconnect(self):
        """Persist observed heartbeat tails and stop the worker (not an HTTP drain).

        Does not raise if storage rejects a pending heartbeat: it logs an
        error, stops the worker, and keeps the unwritten intervals in memory so
        a later disconnect() can retry. Stop heartbeat producers before calling
        this method. This does not protect against abrupt process termination.
        """
        failed = False
        try:
            for bucket_id in list(self.last_heartbeat):
                event = self.last_heartbeat[bucket_id]
                endpoint = self._heartbeat_endpoints[bucket_id]
                if self._queue_heartbeat(bucket_id, endpoint, event.to_json_dict()):
                    del self.last_heartbeat[bucket_id]
                    del self._heartbeat_endpoints[bucket_id]
                else:
                    failed = True
        finally:
            self.request_queue.stop()
            if self.request_queue.ident is not None:
                self.request_queue.join()

            # Throw away old thread object, create new one since same thread cannot be started twice.
            # Also do this after a failed write so reconnect() remains usable; the
            # heartbeat caches above retain only the intervals still needing a write.
            old_queue = self.request_queue
            self.request_queue = RequestQueue(
                self, persistqueue_path=old_queue.persistqueue_path
            )
            # Registrations survive the swap: a stop during bucket creation skips
            # the remaining buckets, which the next connect() must still create.
            self.request_queue._registered_buckets = list(old_queue._registered_buckets)
            # Reset so warn-before-connect fires again if user calls queued ops before reconnecting
            self._warned_queue_before_connect = False

        if failed:
            logger.error(
                "Could not persist pending heartbeats; they stay in memory until "
                "disconnect() is called again and are lost if the process exits"
            )

    def wait_for_start(self, timeout: float = 10) -> None:
        """Wait for server info, limiting each attempt to the remaining budget.

        Connect/read inactivity timeouts do not impose a total deadline on DNS,
        redirects or a peer that keeps sending response bytes.
        """
        if math.isnan(timeout):
            raise ValueError("wait_for_start timeout must not be NaN")
        deadline = monotonic() + timeout
        sleep_time = 0.1
        while True:
            remaining = deadline - monotonic()
            # Always attempt a probe, even once the budget is spent: the final
            # attempt is what detects a server that came up during the last
            # backoff interval (aw-client#132). Every probe gets at least a
            # small floor timeout, so a sliver of remaining budget cannot hand
            # the last attempt a ~1 ms timeout that a just-started server
            # cannot meet. The call can therefore overrun by one connect plus
            # one read floor timeout (~0.2 s at the default). This is the
            # documented contract in README "HTTP timeouts"; do not skip the
            # probe or the floor to save the overrun.
            # Requests applies the scalar separately to connect and read.
            probe_timeout = min(self._watcher_timeout, max(remaining / 2, 0.1))
            try:
                self.get_info(timeout=probe_timeout)
                return
            except (
                req.exceptions.ConnectionError,
                req.exceptions.Timeout,
                req.exceptions.HTTPError,
            ) as e:
                # A reverse proxy answers 502/503/504 until the backend is up;
                # other HTTP errors will not fix themselves (aw-client#172).
                if isinstance(e, req.exceptions.HTTPError):
                    status = e.response.status_code if e.response is not None else None
                    if status not in (502, 503, 504):
                        raise
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise Exception(
                        f"Server at {self.server_address} did not start in time"
                    ) from None
                sleep(min(sleep_time, remaining))
                sleep_time = min(sleep_time * 2, 1.0)

    def _warn_queue_before_connect(self) -> None:
        if self._warned_queue_before_connect or self.request_queue.is_alive():
            return

        warnings.warn(
            "Queued requests require calling connect() or using `with client:` "
            "before buckets can be created and queued events can flush.",
            UserWarning,
            stacklevel=3,
        )
        self._warned_queue_before_connect = True

    def wait_for_queue_empty(self, timeout: Optional[float] = None) -> bool:
        """Wait for all queued requests to be sent. See RequestQueue.wait_for_queue_empty."""
        return self.request_queue.wait_for_queue_empty(timeout=timeout)


QueuedRequest = namedtuple("QueuedRequest", ["endpoint", "data"])
Bucket = namedtuple("Bucket", ["id", "type"])

# Bounds for the delay before retrying a queued request after a
# transient server error (e.g. 429/503), honoring Retry-After if given.
RETRY_DELAY_DEFAULT = 0.5
RETRY_DELAY_MAX = 60.0


def _retry_delay(response: req.Response) -> float:
    """Delay before retrying, honoring the Retry-After header (delta-seconds
    form) if present and sane; the HTTP-date form falls back to the default."""
    try:
        delay = float(response.headers.get("Retry-After", RETRY_DELAY_DEFAULT))
    except ValueError:
        return RETRY_DELAY_DEFAULT
    return max(RETRY_DELAY_DEFAULT, min(delay, RETRY_DELAY_MAX))


def _get_data_dir_tolerating_race(module_name: str) -> str:
    """Return the module data dir, tolerating a concurrent creation race.

    aw_core.dirs.ensure_path_exists (released aw-core <= 0.5.18) does a
    check-then-create, so a second watcher starting at the same moment can win
    the mkdir and raise FileExistsError even though the directory now exists.
    aw-core master fixes this (ActivityWatch/aw-core#228), but until a release
    carrying it ships, retry once: the path exists after the race is lost.
    """
    try:
        return get_data_dir(module_name)
    except FileExistsError:
        return get_data_dir(module_name)


class RequestQueue(threading.Thread):
    """Used to asynchronously send heartbeats.

    Handles:
        - Cases where the server is temporarily unavailable
        - Saves all queued requests to file in case of a server crash
    """

    VERSION = 1  # update this whenever the queue-file format changes

    # HTTP statuses that indicate a transient server-side problem, for which
    # requests are kept in the queue and retried (dropped on anything else).
    # 503 in particular is sent by aw-server when the heartbeat lock times out.
    RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
    # Statuses a reverse proxy sends while the server behind it is not up.
    BACKEND_AWAY_STATUS_CODES = {502, 503, 504}

    # How often sent requests are wiped from the queue's files, at most.
    WIPE_INTERVAL = 60.0
    WIPE_MAX_WAITING = 100

    def __init__(
        self,
        client: ActivityWatchClient,
        persistqueue_path: Optional[str] = None,
    ) -> None:
        threading.Thread.__init__(self, daemon=True)

        self.client = client

        self.connected = False
        # Whether the last request got no answer. `connected` can't tell: with no
        # registered buckets, reconnecting succeeds without asking the server.
        self._unanswered = False
        self._stop_event = threading.Event()

        # Buckets that will have events queued to them, will be created if they don't exist
        self._registered_buckets = []  # type: List[Bucket]

        self._attempt_reconnect_interval = 10

        if persistqueue_path is None:
            data_dir = _get_data_dir_tolerating_race("aw-client")
            queued_dir = os.path.join(data_dir, "queued")
            os.makedirs(queued_dir, exist_ok=True)

            profile = getattr(client, "profile", None)
            suffix = (
                profile_suffix(profile)
                if profile is not None
                else ("-testing" if client.testing else "")
            )
            legacy_name = (
                f"{self.client.client_name}{suffix}.v{self.VERSION}.persistqueue"
            )
            legacy_path = os.path.join(queued_dir, legacy_name)
            default_port = 5666 if client.testing else 5600
            # Older custom queue clients lack server_address; preserve their
            # local-only contract. ActivityWatchClient always supplies it.
            address = getattr(
                client, "server_address", f"http://127.0.0.1:{default_port}"
            )
            destination = _queue_destination(address)
            if destination == ("http", "127.0.0.1", default_port, ""):
                # The sole compatibility owner of an unbound legacy backlog.
                # Keep its path (no move/open-file race with old clients).
                persistqueue_path = legacy_path
                # Mark it before opening it, under the adoption lock, so a
                # non-default client can never rename this live queue (see
                # _adopt_legacy_queue).
                try:
                    with _legacy_queue_lock(legacy_path):
                        with open(_default_owned_marker(legacy_path), "a"):
                            pass
                except OSError as e:
                    logger.warning(
                        "Could not mark legacy queue %s as owned by the default "
                        "server (%s); a non-default client may adopt it",
                        legacy_path,
                        e,
                    )
            else:
                destination_id = hashlib.sha256(
                    json.dumps(destination).encode("utf-8")
                ).hexdigest()
                persistqueue_path = os.path.join(
                    queued_dir,
                    f"{self.client.client_name}{suffix}.v{self.VERSION}."
                    f"destination-{destination_id}.persistqueue",
                )
                try:
                    _adopt_legacy_queue(legacy_path, persistqueue_path)
                except OSError as e:
                    # The lock file or flock() can fail (e.g. another user owns
                    # a 0600 lock file, or flock is unsupported on a network
                    # home). Adoption is best-effort: log and leave the backlog
                    # in place rather than failing to construct the client.
                    logger.warning(
                        "Could not adopt legacy queue %s for this server (%s); "
                        "pending heartbeats stay in the legacy queue",
                        legacy_path,
                        e,
                    )

        logger.debug(f"queue path '{persistqueue_path}'")
        self.persistqueue_path = persistqueue_path

        self._persistqueue = persistqueue.FIFOSQLiteQueue(
            persistqueue_path, multithreading=True, auto_commit=False
        )
        self._current = None  # type: Optional[QueuedRequest]
        self._queue_write_failing = False
        self._wipe_needed = False
        self._last_wipe = float("-inf")

    def _get_next(self) -> Optional[QueuedRequest]:
        # self._current will always hold the next not-yet-sent event,
        # until self._task_done() is called.
        if not self._current:
            try:
                self._current = self._persistqueue.get(block=False)
            except persistqueue.exceptions.Empty:
                return None
        return self._current

    def _task_done(self) -> None:
        # Delivery is finished: retry only the local ack, independently of the
        # server's availability. Always attempt the first ack after delivery;
        # shutdown cancels retries and leaves a failed ack persisted.
        failing = False
        while True:
            try:
                self._persistqueue.task_done()
            except (OSError, sqlite3.OperationalError) as e:
                # Warn once per failure streak to avoid flooding logs every second.
                if not failing:
                    logger.warning(
                        f"Failed to mark queued request done, will retry: {e}"
                    )
                    failing = True
                else:
                    logger.debug(
                        f"Failed to mark queued request done (still failing): {e}"
                    )
                if self.wait(1):
                    return
            else:
                if failing:
                    logger.info("Marking queued request done succeeded again")
                self._wipe_needed = True
                self._current = None
                return

    def _wipe_sent(self) -> None:
        """
        Remove what has been sent from the queue's files.

        SQLite only marks deleted rows as free, and the write-ahead log keeps a
        copy. Window titles stayed readable there after the user had deleted
        them on the server. Requests that still wait are kept. With many of
        them, after a long time offline, rewriting the file is not worth it yet.
        """
        if self._persistqueue.qsize() > self.WIPE_MAX_WAITING:
            return
        self._last_wipe = monotonic()
        queue = self._persistqueue
        conn = cast(sqlite3.Connection, queue._putter)
        try:
            with queue.tran_lock:
                conn.execute("VACUUM")
                busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self._wipe_needed = bool(busy)
        except sqlite3.Error as e:
            logger.debug(f"Could not wipe sent requests, will retry: {e}")
            self._wipe_needed = True

    def _wipe_if_due(self) -> None:
        if self._wipe_needed and monotonic() - self._last_wipe >= self.WIPE_INTERVAL:
            self._wipe_sent()

    def _create_buckets(self) -> None:
        for bucket in self._registered_buckets:
            if self.should_stop():
                break
            self.client.create_bucket(bucket.id, bucket.type)

    def _try_connect(self) -> bool:
        try:  # Try to connect
            self._create_buckets()
            self.connected = True
            logger.info(
                f"Connection to aw-server established by {self.client.client_name}"
            )
        except req.RequestException:
            self.connected = False

        return self.connected

    @property
    def server_away(self) -> bool:
        """Whether requests queued now will have to wait for the server."""
        return self._unanswered or not self.connected

    def wait(self, seconds) -> bool:
        return self._stop_event.wait(seconds)

    def should_stop(self) -> bool:
        return self._stop_event.is_set()

    def wait_for_queue_empty(self, timeout: Optional[float] = None) -> bool:
        """
        Wait until the queue is empty, or until timeout (in seconds) is reached.

        If the queue thread isn't running nothing can be flushed, so only return
        True when the queue is genuinely empty; requests still pending (e.g. queued
        before connect()) return False.

        :param timeout: max time to wait, in seconds. Waits indefinitely if None.
        :return: True if the queue became empty, False if the timeout was reached.
        """
        if not self.is_alive():
            return self._persistqueue.qsize() == 0 and self._current is None

        start_time = monotonic()
        while self._persistqueue.qsize() > 0 or self._current is not None:
            if timeout is not None and monotonic() - start_time >= timeout:
                return False
            if self.wait(0.1):
                # stop() was called while waiting
                return False
        return True

    def _dispatch_request(self) -> None:
        request = self._get_next()
        if not request:
            self._wipe_if_due()
            self.wait(0.2)  # seconds to wait before re-polling the empty queue
            return

        # Custom queue clients (no ActivityWatchClient base) have no watcher
        # limit; call their `_post` as before.
        watcher_post = getattr(self.client, "_watcher_post", None)
        try:
            if watcher_post is None:
                self.client._post(request.endpoint, request.data)
            else:
                watcher_post(request.endpoint, request.data)
            self._unanswered = False
        except (req.exceptions.ConnectionError, req.exceptions.Timeout):
            # Triggered by:
            #   - server not running (connection refused)
            #   - server not responding (timeout)
            # Keep the request in the queue and go back to waiting for the
            # server to become available (the run loop reconnects).
            self.connected = False
            self._unanswered = True
            logger.warning(
                "Connection refused or timeout, will queue requests until connection is available."
            )
            # wait a bit before retrying, so we don't spam the server (or logs), see:
            #  - https://github.com/ActivityWatch/activitywatch/issues/815
            #  - https://github.com/ActivityWatch/activitywatch/issues/756#issuecomment-1266662861
            self.wait(0.5)
            return
        except req.RequestException as e:
            # NOTE: `e.response is not None` matters: Response.__bool__ is
            # False for any non-2xx status, so a plain `if e.response` never
            # matches an error response.
            response = e.response
            # A reverse proxy answers 502/503/504 while aw-server is down (see
            # wait_for_start), so those don't count as the server answering.
            self._unanswered = (
                response is None
                or response.status_code in self.BACKEND_AWAY_STATUS_CODES
            )
            status_code = response.status_code if response is not None else None
            if response is not None and status_code in self.RETRY_STATUS_CODES:
                # Transient server-side problem (busy, overloaded, restarting
                # or behind a flaky proxy) - the request itself is likely
                # fine, so keep it in the queue and retry. Heartbeats are safe
                # to replay: a duplicate of an already-processed heartbeat
                # merges into the last event as a no-op.
                delay = _retry_delay(response)
                logger.warning(
                    f"Server error {status_code}, will retry in {delay}s: {request.endpoint}"
                )
                # stop-aware wait, so a long Retry-After can't block shutdown
                self.wait(delay)
                return
            else:
                # Client errors (e.g. HTTP 400 - bad request, see
                # https://github.com/ActivityWatch/activitywatch/issues/815)
                # are likely to fail forever, so drop the request instead of
                # blocking the queue.
                logger.exception(
                    f"Request failed ({status_code}), not retrying: {request.data}"
                )
        except Exception:
            logger.exception(f"Unknown error, not retrying: {request.data}")

        # Mark the request as done
        self._task_done()

    def run(self) -> None:
        # Before connecting: the server may be away for long.
        self._wipe_sent()

        # A Thread can only start once; never erase a stop requested during bootstrap.
        while not self.should_stop():
            # Connect
            while not self._try_connect():
                logger.warning(
                    f"Not connected to server, {self._persistqueue.qsize()} requests in queue"
                )
                # What was sent before the server went away
                self._wipe_if_due()
                if self.wait(self._attempt_reconnect_interval):
                    break

            # Dispatch requests until connection is lost or thread should stop
            while self.connected and not self.should_stop():
                self._dispatch_request()

        self._wipe_sent()

    def stop(self) -> None:
        self._stop_event.set()

    def add_request(self, endpoint: str, data: dict) -> bool:
        """
        Add a request to the queue.
        Returns False if the request could not be persisted (e.g. disk full),
        so the caller can keep it pending and retry.
        NOTE: Only supports heartbeats
        """
        assert "/heartbeat" in endpoint
        assert isinstance(data, dict)
        try:
            self._persistqueue.put(QueuedRequest(endpoint, data))
        # SQLite reports a full disk as OperationalError, not OSError
        except (OSError, sqlite3.OperationalError) as e:
            # Warn once per failure streak to avoid flooding logs on a full disk.
            if not self._queue_write_failing:
                logger.warning(
                    f"Failed to queue request, possibly due to insufficient disk space: {e}"
                )
                self._queue_write_failing = True
            else:
                logger.debug(f"Failed to queue request (still failing): {e}")
            return False
        if self._queue_write_failing:
            logger.info("Queueing requests succeeded again")
            self._queue_write_failing = False
        return True

    def register_bucket(self, bucket_id: str, event_type: str) -> None:
        bucket = Bucket(bucket_id, event_type)
        if bucket not in self._registered_buckets:
            self._registered_buckets.append(bucket)

        if not self.connected:
            return

        try:
            self.client.create_bucket(bucket_id, event_type)
        except req.RequestException:
            self.connected = False
