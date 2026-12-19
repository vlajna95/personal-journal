"""OneDrive storage for entry attachments, via the Microsoft Graph API.

Files are stored in the user's OneDrive under ``PersonalJournal/<YYYY-MM-DD>/``.
Sign-in uses MSAL (public client, system browser + localhost redirect).
The MSAL token cache holds a refresh token, so it is kept in the journal
database encrypted with the journal key, never in plain text.

This module has no wx dependency: every call is blocking and is meant to
run on a worker thread (see attachments_ui.run_task).

Setup (once, by whoever builds the app):
  1. Azure portal -> Microsoft Entra ID -> App registrations -> New registration.
     Supported accounts: "Personal Microsoft accounts" (and/or work/school).
  2. Authentication -> Add platform -> "Mobile and desktop applications",
     redirect URI ``http://localhost``. Enable "Allow public client flows".
  3. API permissions -> Microsoft Graph -> Delegated: Files.ReadWrite, User.Read.
  4. Put the Application (client) ID in CLIENT_ID below, or in settings.ini
     as ``onedrive_client_id = ...``.
"""

from __future__ import annotations
import threading
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote
import msal
import requests
from cryptography.fernet import Fernet
import crypto_utils
import database
import settings

# Application (client) ID of the Azure app registration. settings.ini wins.
CLIENT_ID = "c16111cc-c85b-4b22-b8e9-1118af1db464"
AUTHORITY = "https://login.microsoftonline.com/common"
SCOPES = ["Files.ReadWrite", "User.Read"]

GRAPH = "https://graph.microsoft.com/v1.0"
ROOT_FOLDER = "PersonalJournal"

SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024    # Graph's limit for a single PUT
CHUNK_SIZE = 320 * 1024 * 32              # 10 MiB, must be a multiple of 320 KiB
TIMEOUT = 60                              # seconds per HTTP request
INTERACTIVE_TIMEOUT = 300                 # seconds to finish sign-in in the browser

_CACHE_META_KEY = "onedrive_token_cache"

ProgressFn = Callable[[Optional[int]], None]   # percent 0-100, or None = unknown


class OneDriveError(Exception):
    """Any failure talking to OneDrive; str(e) is shown to the user."""


class NotConfiguredError(OneDriveError):
    """No client ID is configured."""


class CancelledError(OneDriveError):
    """The user cancelled the operation."""


def client_id() -> str:
    return settings.get("onedrive_client_id", "").strip() or CLIENT_ID


class OneDriveClient:
    """One instance per unlocked session; it needs the journal key."""

    def __init__(self, fernet: Fernet):
        self._fernet = fernet
        self._lock = threading.Lock()
        self._cache = msal.SerializableTokenCache()
        stored = database.get_meta(_CACHE_META_KEY)
        if stored:
            try:
                self._cache.deserialize(crypto_utils.decrypt(fernet, stored))
            except Exception:
                pass  # unreadable cache: user simply signs in again
        self._app: Optional[msal.PublicClientApplication] = None

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def _get_app(self) -> msal.PublicClientApplication:
        if self._app is None:
            cid = client_id()
            if not cid:
                raise NotConfiguredError("OneDrive client ID is not configured")
            self._app = msal.PublicClientApplication(
                cid, authority=AUTHORITY, token_cache=self._cache
            )
        return self._app

    def _save_cache(self) -> None:
        if self._cache.has_state_changed:
            database.set_meta(
                _CACHE_META_KEY,
                crypto_utils.encrypt(self._fernet, self._cache.serialize()),
            )
            self._cache.has_state_changed = False

    def _silent_token(self) -> Optional[str]:
        app = self._get_app()
        accounts = app.get_accounts()
        if not accounts:
            return None
        result = app.acquire_token_silent(SCOPES, account=accounts[0])
        self._save_cache()
        if result and "access_token" in result:
            return result["access_token"]
        return None

    def is_signed_in(self) -> bool:
        """True if a cached account exists (no network call)."""
        try:
            return bool(self._get_app().get_accounts())
        except NotConfiguredError:
            return False

    def account_name(self) -> str:
        try:
            accounts = self._get_app().get_accounts()
        except NotConfiguredError:
            return ""
        return accounts[0].get("username", "") if accounts else ""

    def sign_in(self) -> None:
        """Get a token, opening the browser if no cached sign-in works. Blocking."""
        with self._lock:
            if self._silent_token():
                return
            app = self._get_app()
            try:
                result = app.acquire_token_interactive(
                    SCOPES,
                    prompt="select_account",
                    timeout=INTERACTIVE_TIMEOUT,
                )
            except Exception as exc:  # browser could not be opened, timeout, ...
                raise OneDriveError(str(exc)) from exc
            self._save_cache()
            if "access_token" not in result:
                raise OneDriveError(
                    result.get("error_description") or result.get("error") or "sign-in failed"
                )

    def sign_out(self) -> None:
        with self._lock:
            try:
                app = self._get_app()
                for acc in app.get_accounts():
                    app.remove_account(acc)
            except NotConfiguredError:
                pass
            self._cache = msal.SerializableTokenCache()
            self._app = None
            database.delete_meta(_CACHE_META_KEY)

    def _token(self) -> str:
        with self._lock:
            token = self._silent_token()
        if token:
            return token
        self.sign_in()
        with self._lock:
            token = self._silent_token()
        if not token:
            raise OneDriveError("sign-in failed")
        return token

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _request(self, method: str, url: str, **kwargs) -> requests.Response:
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self._token()}"
        try:
            resp = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as exc:
            raise OneDriveError(str(exc)) from exc
        return resp

    @staticmethod
    def _raise_for(resp: requests.Response) -> None:
        if resp.ok:
            return
        try:
            err = resp.json().get("error", {})
            msg = err.get("message") or err.get("code") or resp.reason
        except ValueError:
            msg = resp.reason
        raise OneDriveError(f"{resp.status_code}: {msg}")

    @staticmethod
    def _remote_path(folder: str, filename: str) -> str:
        return quote(f"{ROOT_FOLDER}/{folder}/{filename}", safe="/")

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------

    def upload(
        self,
        local_path: Path,
        folder: str,
        progress: ProgressFn,
        cancel: threading.Event,
    ) -> dict:
        """Upload *local_path* to PersonalJournal/<folder>/.

        An existing file with the same name is kept: OneDrive renames the
        new one. Returns {"id", "name", "size"} of the created item.
        """
        size = local_path.stat().st_size
        path = self._remote_path(folder, local_path.name)

        if size <= SIMPLE_UPLOAD_LIMIT:
            progress(None)
            with local_path.open("rb") as fh:
                data = fh.read()
            if cancel.is_set():
                raise CancelledError("cancelled")
            resp = self._request(
                "PUT",
                f"{GRAPH}/me/drive/root:/{path}:/content",
                params={"@microsoft.graph.conflictBehavior": "rename"},
                data=data,
                headers={"Content-Type": "application/octet-stream"},
            )
            self._raise_for(resp)
            item = resp.json()
            return {"id": item["id"], "name": item["name"], "size": item.get("size", size)}

        # Large file: resumable upload session, sent in chunks.
        resp = self._request(
            "POST",
            f"{GRAPH}/me/drive/root:/{path}:/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": "rename"}},
        )
        self._raise_for(resp)
        upload_url = resp.json()["uploadUrl"]

        try:
            with local_path.open("rb") as fh:
                offset = 0
                while offset < size:
                    if cancel.is_set():
                        raise CancelledError("cancelled")
                    chunk = fh.read(CHUNK_SIZE)
                    end = offset + len(chunk) - 1
                    try:
                        # The upload URL is pre-authenticated: no Authorization header.
                        r = requests.put(
                            upload_url,
                            data=chunk,
                            headers={
                                "Content-Length": str(len(chunk)),
                                "Content-Range": f"bytes {offset}-{end}/{size}",
                            },
                            timeout=TIMEOUT * 5,
                        )
                    except requests.RequestException as exc:
                        raise OneDriveError(str(exc)) from exc
                    self._raise_for(r)
                    offset = end + 1
                    progress(int(offset * 100 / size))
                    if r.status_code in (200, 201):
                        item = r.json()
                        return {"id": item["id"], "name": item["name"], "size": item.get("size", size)}
        except BaseException:
            try:
                requests.delete(upload_url, timeout=TIMEOUT)
            except requests.RequestException:
                pass
            raise
        raise OneDriveError("upload did not complete")

    def download(
        self,
        item_id: str,
        dest: Path,
        progress: ProgressFn,
        cancel: threading.Event,
    ) -> None:
        """Download the item to *dest*. A partial file is removed on failure."""
        headers = {"Authorization": f"Bearer {self._token()}"}
        url = f"{GRAPH}/me/drive/items/{quote(item_id)}/content"
        try:
            with requests.get(url, headers=headers, stream=True, timeout=TIMEOUT) as resp:
                self._raise_for(resp)
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                progress(0 if total else None)
                with dest.open("wb") as fh:
                    for block in resp.iter_content(256 * 1024):
                        if cancel.is_set():
                            raise CancelledError("cancelled")
                        fh.write(block)
                        done += len(block)
                        if total:
                            progress(int(done * 100 / total))
        except requests.RequestException as exc:
            dest.unlink(missing_ok=True)
            raise OneDriveError(str(exc)) from exc
        except BaseException:
            dest.unlink(missing_ok=True)
            raise

    def delete(self, item_id: str) -> None:
        """Move the item to the OneDrive recycle bin. Already gone counts as success."""
        resp = self._request("DELETE", f"{GRAPH}/me/drive/items/{quote(item_id)}")
        if resp.status_code == 404:
            return
        self._raise_for(resp)
