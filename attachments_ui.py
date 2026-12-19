"""wx side of entry attachments: the Attachments dialog and OneDrive task helpers.

Network work runs on a worker thread while a progress dialog keeps the UI
responsive; see run_task().
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import wx
from cryptography.fernet import Fernet

import database
import onedrive
from i18n import format_date, t

try:
    import UniversalSpeech as _us

    def _speak(msg: str) -> None:
        try:
            _us.say(msg)
        except Exception:
            pass
except Exception:
    def _speak(msg: str) -> None:  # type: ignore[misc]
        pass


# Opened attachments are downloaded here and removed on lock / exit.
TEMP_DIR = Path(tempfile.gettempdir()) / "PersonalJournal-attachments"


# ---------------------------------------------------------------------------
# Session client
# ---------------------------------------------------------------------------

_client: Optional[onedrive.OneDriveClient] = None
_client_fernet: Optional[Fernet] = None


def get_client(fernet: Fernet) -> onedrive.OneDriveClient:
    """Return the OneDrive client for the current unlocked session."""
    global _client, _client_fernet
    if _client is None or _client_fernet is not fernet:
        _client = onedrive.OneDriveClient(fernet)
        _client_fernet = fernet
    return _client


def end_session() -> None:
    """Forget the client (it holds tokens in memory) and remove opened temp files."""
    global _client, _client_fernet
    _client = None
    _client_fernet = None
    shutil.rmtree(TEMP_DIR, ignore_errors=True)


# ---------------------------------------------------------------------------
# Background tasks with a progress dialog
# ---------------------------------------------------------------------------

Report = Callable[..., None]   # report(percent=None, message=None)


def run_task(
    parent: wx.Window,
    message: str,
    fn: Callable[[Report, threading.Event], object],
    abandon_on_cancel: bool = False,
):
    """Run fn(report, cancel_event) on a worker thread and return its result.

    A modal progress dialog with a Cancel button is shown meanwhile.
    Exceptions raised by *fn* are re-raised here. When the user cancels,
    *cancel_event* is set and CancelledError is raised once *fn* stops
    (or at once if *abandon_on_cancel*, for work that cannot be interrupted,
    such as waiting for the browser sign-in).
    """
    state = {"percent": None, "message": message, "result": None, "error": None}
    done = threading.Event()
    cancel = threading.Event()

    def report(percent: Optional[int] = None, message: Optional[str] = None) -> None:
        state["percent"] = percent
        if message is not None:
            state["message"] = message

    def worker() -> None:
        try:
            state["result"] = fn(report, cancel)
        except BaseException as exc:  # handed over to the UI thread
            state["error"] = exc
        finally:
            done.set()

    threading.Thread(target=worker, daemon=True).start()

    dlg = wx.ProgressDialog(
        t("attach.progress_title"),
        message,
        maximum=100,
        parent=parent,
        style=wx.PD_APP_MODAL | wx.PD_CAN_ABORT | wx.PD_ELAPSED_TIME,
    )
    try:
        while not done.wait(0.1):
            if state["percent"] is None:
                keep_going, _ = dlg.Pulse(state["message"])
            else:
                keep_going, _ = dlg.Update(min(int(state["percent"]), 99), state["message"])
            if not keep_going and not cancel.is_set():
                cancel.set()
                if abandon_on_cancel:
                    raise onedrive.CancelledError("cancelled")
    finally:
        dlg.Destroy()

    if state["error"] is not None:
        raise state["error"]
    if cancel.is_set():
        raise onedrive.CancelledError("cancelled")
    return state["result"]


def show_error(parent: wx.Window, exc: Exception) -> None:
    """Report a OneDrive failure; a cancellation is not reported."""
    if isinstance(exc, onedrive.CancelledError):
        return
    if isinstance(exc, onedrive.NotConfiguredError):
        msg = t("attach.err_not_configured")
    else:
        msg = t("attach.err_failed", error=str(exc))
    wx.MessageBox(msg, t("attach.err_title"), wx.OK | wx.ICON_ERROR, parent)


def ensure_signed_in(parent: wx.Window, client: onedrive.OneDriveClient) -> bool:
    """Sign in if needed (browser). Returns False if it failed or was cancelled."""
    if not onedrive.client_id():
        show_error(parent, onedrive.NotConfiguredError(""))
        return False
    if client.is_signed_in():
        return True   # an expired session is renewed by the operation itself
    try:
        run_task(
            parent,
            t("attach.signing_in"),
            lambda report, cancel: client.sign_in(),
            abandon_on_cancel=True,
        )
        return True
    except Exception as exc:
        show_error(parent, exc)
        return False


def format_size(n: int) -> str:
    if n < 1024:
        return t("attach.size_b", n=n)
    for key, div in (("attach.size_kb", 1024), ("attach.size_mb", 1024 ** 2), ("attach.size_gb", 1024 ** 3)):
        if n < div * 1024 or key == "attach.size_gb":
            return t(key, n=f"{n / div:.1f}")
    return str(n)


# ---------------------------------------------------------------------------
# Removing attachments when their note or diary goes away
# ---------------------------------------------------------------------------

def delete_remote_files(parent: wx.Window, fernet: Fernet, attachments: list[dict], question: str) -> None:
    """Ask whether to delete *attachments* from OneDrive too, and do it.

    Called after the user confirmed deleting the note or diary that owns
    them. Answering No keeps the files on OneDrive.
    """
    if not attachments:
        return
    answer = wx.MessageBox(
        question,
        t("attach.delete_owner_title"),
        wx.YES_NO | wx.YES_DEFAULT | wx.ICON_QUESTION,
        parent,
    )
    if answer != wx.YES:
        return
    client = get_client(fernet)
    if not ensure_signed_in(parent, client):
        return

    def job(report, cancel):
        errors = []
        for i, att in enumerate(attachments):
            if cancel.is_set():
                break
            report(int(i * 100 / len(attachments)))
            try:
                client.delete(att["item_id"])
            except onedrive.OneDriveError as exc:
                errors.append(f"{att['name']}: {exc}")
        return errors

    try:
        errors = run_task(parent, t("attach.deleting"), job)
    except Exception as exc:
        show_error(parent, exc)
        return
    if errors:
        wx.MessageBox(
            t("attach.err_partial", error="\n".join(errors)).replace("\\n", "\n"),
            t("attach.err_title"),
            wx.OK | wx.ICON_WARNING,
            parent,
        )


# ---------------------------------------------------------------------------
# Attachments dialog
# ---------------------------------------------------------------------------

class AttachmentsDialog(wx.Dialog):
    """List, add, open, save and remove the files attached to one entry."""

    def __init__(
        self,
        parent,
        fernet: Fernet,
        owner_type: str,
        owner_key: str,
        folder: str,
        title: str,
    ):
        super().__init__(parent, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self._fernet = fernet
        self._owner_type = owner_type
        self._owner_key = owner_key
        self._folder = folder            # remote sub-folder: the entry's date
        self._client = get_client(fernet)
        self._items: list[dict] = []
        self.changed = False
        self._build_ui()
        self._refresh()
        self.SetSize((560, 400))
        self.SetMinSize((420, 300))
        self.Centre()

    def _build_ui(self):
        panel = wx.Panel(self)
        sizer = wx.BoxSizer(wx.VERTICAL)

        lbl = wx.StaticText(panel, label=t("attach.label_list"))
        sizer.Add(lbl, 0, wx.LEFT | wx.TOP | wx.RIGHT, 10)
        self._list = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.BORDER_SUNKEN)
        self._list.SetName(t("attach.accessible_list"))
        self._list.InsertColumn(0, t("attach.col_name"), width=260)
        self._list.InsertColumn(1, t("attach.col_size"), width=90)
        self._list.InsertColumn(2, t("attach.col_added"), width=150)
        sizer.Add(self._list, 1, wx.EXPAND | wx.ALL, 10)

        self._account = wx.StaticText(panel, label="")
        sizer.Add(self._account, 0, wx.LEFT | wx.RIGHT, 10)
        location = wx.StaticText(panel, label=t("attach.location"))
        sizer.Add(location, 0, wx.LEFT | wx.RIGHT | wx.TOP, 10)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self._btn_add    = wx.Button(panel, label=t("attach.btn_add"))
        self._btn_open   = wx.Button(panel, label=t("attach.btn_open"))
        self._btn_save   = wx.Button(panel, label=t("attach.btn_save"))
        self._btn_remove = wx.Button(panel, label=t("attach.btn_remove"))
        for b in (self._btn_add, self._btn_open, self._btn_save, self._btn_remove):
            btn_row.Add(b, 0, wx.RIGHT, 4)
        sizer.Add(btn_row, 0, wx.ALL, 10)

        close_sizer = wx.StdDialogButtonSizer()
        close_btn = wx.Button(panel, wx.ID_CLOSE)
        close_sizer.AddButton(close_btn)
        close_sizer.Realize()
        sizer.Add(close_sizer, 0, wx.ALIGN_RIGHT | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)

        panel.SetSizer(sizer)
        self.SetEscapeId(wx.ID_CLOSE)

        self._btn_add.Bind(wx.EVT_BUTTON, lambda e: self._on_add())
        self._btn_open.Bind(wx.EVT_BUTTON, lambda e: self._on_open())
        self._btn_save.Bind(wx.EVT_BUTTON, lambda e: self._on_save())
        self._btn_remove.Bind(wx.EVT_BUTTON, lambda e: self._on_remove())
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.EndModal(wx.ID_CLOSE))
        self._list.Bind(wx.EVT_LIST_ITEM_SELECTED, lambda e: self._update_buttons())
        self._list.Bind(wx.EVT_LIST_ITEM_DESELECTED, lambda e: self._update_buttons())
        self._list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda e: self._on_open())
        self._list.Bind(wx.EVT_KEY_DOWN, self._on_list_key)

    def _refresh(self, select: int = 0):
        self._items = database.get_attachments(self._owner_type, self._owner_key, self._fernet)
        self._list.DeleteAllItems()
        for idx, att in enumerate(self._items):
            self._list.InsertItem(idx, att["name"])
            self._list.SetItem(idx, 1, format_size(att["size"]))
            try:
                # created_at is stored in UTC by SQLite's datetime('now').
                dt = datetime.fromisoformat(att["created_at"] + "+00:00").astimezone()
                added = format_date(dt, "%d %B %Y, %H:%M")
            except ValueError:
                added = att["created_at"]
            self._list.SetItem(idx, 2, added)
        if self._items:
            select = max(0, min(select, len(self._items) - 1))
            self._list.Select(select)
            self._list.Focus(select)
            self._list.SetFocus()
        else:
            self._btn_add.SetFocus()
        self._update_account()
        self._update_buttons()

    def _update_account(self):
        name = self._client.account_name()
        if name:
            self._account.SetLabel(t("attach.account", account=name))
        else:
            self._account.SetLabel(t("attach.not_signed_in"))
        self.Layout()

    def _update_buttons(self):
        has_sel = self._list.GetFirstSelected() >= 0
        for b in (self._btn_open, self._btn_save, self._btn_remove):
            b.Enable(has_sel)

    def _selected(self) -> list[dict]:
        result = []
        idx = self._list.GetFirstSelected()
        while idx >= 0:
            result.append(self._items[idx])
            idx = self._list.GetNextSelected(idx)
        return result

    def _on_list_key(self, event):
        if event.GetKeyCode() == wx.WXK_DELETE:
            self._on_remove()
        else:
            event.Skip()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def _on_add(self):
        dlg = wx.FileDialog(
            self,
            t("attach.add_dialog_title"),
            wildcard="*.*",
            style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST,
        )
        paths = [Path(p) for p in dlg.GetPaths()] if dlg.ShowModal() == wx.ID_OK else []
        dlg.Destroy()
        if not paths or not ensure_signed_in(self, self._client):
            self._update_account()
            return
        self._update_account()

        added = []

        def job(report, cancel):
            for i, path in enumerate(paths, start=1):
                report(None, t("attach.uploading", name=path.name, i=i, n=len(paths)))
                item = self._client.upload(path, self._folder, lambda p: report(p), cancel)
                # Record each file as soon as it is on OneDrive, so a later
                # failure does not leave earlier uploads untracked.
                database.add_attachment(
                    self._owner_type, self._owner_key,
                    item["name"], item["id"], item["size"], self._fernet,
                )
                added.append(item)

        try:
            run_task(self, t("attach.uploading", name=paths[0].name, i=1, n=len(paths)), job)
        except Exception as exc:
            show_error(self, exc)
        if added:
            self.changed = True
            _speak(t("attach.added", n=len(added)))
        self._refresh(select=len(self._items) + len(added) - 1)

    def _download(self, att: dict, dest: Path) -> bool:
        try:
            run_task(
                self,
                t("attach.downloading", name=att["name"]),
                lambda report, cancel: self._client.download(att["item_id"], dest, report, cancel),
            )
            return True
        except Exception as exc:
            show_error(self, exc)
            return False

    def _on_open(self):
        sel = self._selected()
        if not sel or not ensure_signed_in(self, self._client):
            return
        att = sel[0]
        folder = TEMP_DIR / str(att["id"])
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / att["name"]
        if not dest.exists() and not self._download(att, dest):
            return
        try:
            os.startfile(str(dest))
        except OSError as exc:
            show_error(self, onedrive.OneDriveError(str(exc)))

    def _on_save(self):
        sel = self._selected()
        if not sel:
            return
        att = sel[0]
        dlg = wx.FileDialog(
            self,
            t("attach.save_dialog_title"),
            defaultFile=att["name"],
            wildcard="*.*",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
        )
        path = Path(dlg.GetPath()) if dlg.ShowModal() == wx.ID_OK else None
        dlg.Destroy()
        if path is None or not ensure_signed_in(self, self._client):
            return
        if self._download(att, path):
            _speak(t("attach.saved"))

    def _on_remove(self):
        sel = self._selected()
        if not sel:
            return
        att = sel[0]
        idx = self._list.GetFirstSelected()
        confirm = wx.MessageBox(
            t("attach.remove_confirm_msg", name=att["name"]),
            t("attach.remove_confirm_title"),
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if confirm != wx.YES or not ensure_signed_in(self, self._client):
            return
        try:
            run_task(
                self,
                t("attach.deleting"),
                lambda report, cancel: self._client.delete(att["item_id"]),
            )
        except Exception as exc:
            show_error(self, exc)
            return
        database.delete_attachment(att["id"])
        shutil.rmtree(TEMP_DIR / str(att["id"]), ignore_errors=True)
        self.changed = True
        _speak(t("attach.removed", name=att["name"]))
        self._refresh(select=idx)
