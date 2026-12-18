import json
import hashlib
import logging
import os
import tempfile
import threading
import time
from decimal import Decimal
from pathlib import Path

import requests

try:
    import fcntl
except ImportError:  # Production runs on Linux.
    fcntl = None


logger = logging.getLogger("donations.boosty.api")
_oauth_lock = threading.Lock()


def event_external_id(payload):
    """Build a stable ID for stat events, which do not expose an API ID."""
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return "event:{}".format(digest)


def next_page_offset(current_offset, item_count, extra, requested_limit):
    """Return Boosty's next offset, or ``None`` at a verified page end.

    Boosty may cap a response below the requested limit.  Therefore a short
    page is not an end-of-history signal when ``extra.offset``/``total`` says
    that more data exists.
    """
    extra = extra or {}
    if extra.get("isLast") is True or item_count <= 0:
        return None

    next_offset = extra.get("offset")
    if next_offset not in (None, "", current_offset, str(current_offset)):
        try:
            total = int(extra.get("total"))
            if total > 0 and int(next_offset) >= total:
                return None
        except (TypeError, ValueError):
            pass
        return next_offset

    try:
        fallback = int(current_offset) + int(item_count)
    except (TypeError, ValueError):
        fallback = None

    try:
        total = int(extra.get("total"))
    except (TypeError, ValueError):
        total = None
    if total is not None and total > 0:
        return fallback if fallback is not None and fallback < total else None
    if requested_limit is None or item_count < requested_limit:
        return None
    return fallback


class BoostyApiError(RuntimeError):
    def __init__(self, message, status_code=None, payload=None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class BoostyOAuthError(BoostyApiError):
    pass


class BoostyDialogIndex:
    def __init__(self):
        self.started_at = time.monotonic()
        self.ids = {}
        self.offset = 0
        self.offsets_seen = {"0"}
        self.completed_at = None


class BoostyApiClient:
    """Small synchronous client for the endpoints present in the reference.

    APScheduler invokes the integration from a regular worker thread, so using
    the project's existing ``requests`` dependency avoids introducing a second
    async runtime. Refreshed OAuth tokens are persisted in the configured,
    git-ignored state file.
    """

    def __init__(self, config, dialog_index=None):
        self.base_url = str(config.get("BOOSTY_API_BASE_URL") or "").rstrip("/")
        self.blog = str(config.get("BOOSTY_BLOG_NAME") or "")
        self.timeout = float(config.get("BOOSTY_API_TIMEOUT_SECONDS", 30))
        self.retries = int(config.get("BOOSTY_API_RETRY_COUNT", 3))
        self.backoff = float(config.get("BOOSTY_API_RETRY_BACKOFF_SECONDS", 1))
        self.max_backoff = float(config.get("BOOSTY_API_MAX_BACKOFF_SECONDS", 30))
        self.refresh_path = str(config.get("BOOSTY_OAUTH_REFRESH_PATH", "/oauth/token"))
        self.user_agent = str(config.get("BOOSTY_API_USER_AGENT", "onyx-forum-boosty/1.0"))
        self.state_path = config.get("BOOSTY_AUTH_STATE_PATH")
        self.session = requests.Session()
        self.dialog_index = dialog_index if dialog_index is not None else BoostyDialogIndex()
        self._dialog_pages_read = 0
        self.session.headers.update({
            "Accept": "application/json, text/plain, */*",
            "User-Agent": self.user_agent,
        })
        self.auth = {
            "access_token": str(config.get("BOOSTY_ACCESS_TOKEN") or ""),
            "refresh_token": str(config.get("BOOSTY_REFRESH_TOKEN") or ""),
            "token_type": str(config.get("BOOSTY_TOKEN_TYPE") or "Bearer"),
            "expires_at": int(config.get("BOOSTY_TOKEN_EXPIRES_AT") or 0),
            "client_id": str(config.get("BOOSTY_CLIENT_ID") or ""),
            "client_secret": str(config.get("BOOSTY_CLIENT_SECRET") or ""),
            "redirect_uri": str(config.get("BOOSTY_REDIRECT_URI") or ""),
            "scope": str(config.get("BOOSTY_SCOPE") or ""),
        }
        self._load_auth_state()
        if not self.base_url:
            raise BoostyApiError("BOOSTY_API_BASE_URL is not configured")
        if not self.blog:
            raise BoostyApiError("BOOSTY_BLOG_NAME is not configured")

    def close(self):
        self.session.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def _load_auth_state(self):
        if not self.state_path:
            return
        path = Path(self.state_path)
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                for key in self.auth:
                    first, *rest = key.split("_")
                    alias = first + "".join(part.title() for part in rest)
                    value = payload.get(key, payload.get(alias))
                    if value not in (None, ""):
                        self.auth[key] = value
        except (OSError, ValueError):
            logger.exception("Failed to load Boosty OAuth state from %s", path)

    def _save_auth_state(self):
        if not self.state_path:
            return
        path = Path(self.state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                json.dump(self.auth, handle, ensure_ascii=False, indent=2)
            os.replace(str(temporary), str(path))
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def _headers(self, authenticated):
        if not authenticated or not self.auth["access_token"]:
            return {}
        return {"Authorization": "{} {}".format(self.auth["token_type"], self.auth["access_token"])}

    @staticmethod
    def _payload(response):
        try:
            # Boosty amounts must never pass through binary floating point.
            # requests.Response.json() does not expose parse_float, therefore
            # parse the original response body explicitly.
            return json.loads(response.text, parse_float=Decimal)
        except ValueError:
            return {"text": response.text[:2000]}

    def _exchange_refresh_token(self):
        if not self.auth["refresh_token"]:
            raise BoostyOAuthError("Boosty refresh token is not configured")
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self.auth["refresh_token"],
        }
        for key in ("client_id", "client_secret", "redirect_uri", "scope"):
            if self.auth[key]:
                form[key] = self.auth[key]
        try:
            response = self.session.post(
                self.base_url + "/" + self.refresh_path.lstrip("/"),
                data=form,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise BoostyOAuthError("Boosty OAuth refresh request failed ({})".format(type(exc).__name__)) from None
        payload = self._payload(response)
        if response.status_code >= 400 or not isinstance(payload, dict) or not payload.get("access_token"):
            error = payload.get("error") if isinstance(payload, dict) else None
            description = "Boosty OAuth refresh failed (HTTP {})".format(response.status_code)
            if error in ("invalid_grant", "invalid_client", "invalid_scope", "unauthorized_client"):
                description += ": " + error
            raise BoostyOAuthError(description, response.status_code)
        self.auth["access_token"] = str(payload["access_token"])
        self.auth["refresh_token"] = str(payload.get("refresh_token") or self.auth["refresh_token"])
        self.auth["token_type"] = str(payload.get("token_type") or payload.get("tokenType") or "Bearer")
        expires_in = payload.get("expires_in") or payload.get("expiresIn")
        self.auth["expires_at"] = int(time.time()) + int(expires_in) if expires_in else 0
        self._save_auth_state()

    def _token_expires_soon(self):
        expires_at = int(self.auth["expires_at"] or 0)
        return expires_at and int(time.time()) + 30 >= expires_at

    def refresh(self):
        with _oauth_lock:
            if not self.state_path:
                self._exchange_refresh_token()
                return
            # Serialize refreshes between the scheduler and web requests. Boosty
            # can rotate the refresh token, so reload it after acquiring the lock.
            path = Path(self.state_path)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.with_suffix(path.suffix + ".lock").open("a") as lock:
                    if fcntl is not None:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                    previous = self.auth["access_token"], self.auth["refresh_token"]
                    self._load_auth_state()
                    current = self.auth["access_token"], self.auth["refresh_token"]
                    if current != previous and self.auth["access_token"] and not self._token_expires_soon():
                        return
                    self._exchange_refresh_token()
            except OSError as exc:
                raise BoostyOAuthError("Could not update Boosty OAuth state at {} ({})".format(path, type(exc).__name__)) from None

    def ensure_authenticated(self):
        if not self.auth["access_token"] or (self.auth["refresh_token"] and self._token_expires_soon()):
            self.refresh()

    def request(self, method, path, authenticated=True, retry_401=True, **kwargs):
        if authenticated and retry_401:
            self.ensure_authenticated()

        last_error = None
        for attempt in range(self.retries + 1):
            try:
                response = self.session.request(
                    method,
                    self.base_url + "/" + path.lstrip("/"),
                    headers=self._headers(authenticated),
                    timeout=self.timeout,
                    **kwargs
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt >= self.retries:
                    raise BoostyApiError("Boosty request failed: {}".format(exc))
                time.sleep(min(self.backoff * (2 ** attempt), self.max_backoff))
                continue

            if response.status_code == 401 and authenticated:
                if retry_401 and self.auth["refresh_token"]:
                    self.refresh()
                    return self.request(method, path, authenticated=authenticated, retry_401=False, **kwargs)
                raise BoostyOAuthError("Boosty rejected the OAuth access token (HTTP 401)", 401)

            if response.status_code == 429 or response.status_code >= 500:
                if attempt < self.retries:
                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = float(retry_after) if retry_after else self.backoff * (2 ** attempt)
                    except (TypeError, ValueError):
                        delay = self.backoff * (2 ** attempt)
                    time.sleep(min(delay, self.max_backoff))
                    continue

            payload = self._payload(response)
            if response.status_code >= 400:
                raise BoostyApiError(
                    "Boosty HTTP {} for {} {}".format(response.status_code, method, path),
                    response.status_code,
                    payload,
                )
            return payload
        raise BoostyApiError("Boosty request failed: {}".format(last_error))

    def donation_sales(self, limit, offset=0):
        payload = self.request(
            "GET",
            "/v1/blog/{}/sales/donation/".format(self.blog),
            params={"limit": int(limit), "offset": int(offset)},
        )
        data = payload.get("data") or {}
        return data.get("donationsSales") or [], payload.get("extra") or {}

    def stat_events(self, timestamp_from, timestamp_to, limit, offset=None):
        params = {
            "from": int(timestamp_from),
            "to": int(timestamp_to),
            "limit": int(limit),
        }
        if offset not in (None, ""):
            params["offset"] = offset
        payload = self.request(
            "GET",
            "/v1/blog/stat/{}/events".format(self.blog),
            params=params,
        )
        return payload.get("data") or [], payload.get("extra") or {}

    def subscribers(self, limit, offset=0):
        payload = self.request(
            "GET",
            "/v1/blog/{}/subscribers".format(self.blog),
            params={"limit": int(limit), "offset": int(offset)},
        )
        return payload.get("data") or [], payload

    def find_dialog_id(self, boosty_user_id, max_pages=20):
        user_id = str(boosty_user_id)
        index = self.dialog_index
        if user_id in index.ids:
            return index.ids[user_id]
        while index.completed_at is None and self._dialog_pages_read < max_pages:
            offset = index.offset
            self._dialog_pages_read += 1
            payload = self.request("GET", "/v1/dialog/", params={"offset": offset} if offset else None)
            dialogs = payload.get("data") or []
            for dialog in dialogs:
                chatmate = dialog.get("chatmate") or {}
                if chatmate.get("id") is not None and dialog.get("id") is not None:
                    index.ids[str(chatmate["id"])] = str(dialog["id"])
            next_offset = next_page_offset(offset, len(dialogs), payload.get("extra"), requested_limit=None)
            if next_offset is None or str(next_offset) in index.offsets_seen:
                index.completed_at = time.monotonic()
            else:
                index.offsets_seen.add(str(next_offset))
                index.offset = next_offset
            if user_id in index.ids:
                return index.ids[user_id]
        return None

    def send_dialog_message(self, dialog_id, message):
        editor_payload = json.dumps([
            {
                "type": "text",
                "content": json.dumps([message, "unstyled", []], ensure_ascii=False),
                "modificator": "",
            },
            {"type": "text", "content": "", "modificator": "BLOCK_END"},
        ], ensure_ascii=False)
        try:
            return self.request(
                "POST",
                "/v1/dialog/{}/message".format(dialog_id),
                data={"data": editor_payload, "teaser_data": "[]"},
            )
        except BoostyApiError as exc:
            if isinstance(exc, BoostyOAuthError) or exc.status_code != 403:
                raise
            try:
                dialog = self.request("GET", "/v1/dialog/{}".format(dialog_id))
            except BoostyOAuthError:
                raise
            except BoostyApiError:
                dialog = {}
            relation = (dialog.get("relation") or {}) if isinstance(dialog, dict) else {}
            if relation.get("canWrite") is False:
                raise BoostyApiError("{} (relation.canWrite=false)".format(exc), 403) from None
            raise
