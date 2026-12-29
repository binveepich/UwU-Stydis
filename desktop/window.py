"""The window of the app. It shows the pages of desktop/server.py with the WebView2 that comes with Windows."""
import ctypes
import logging
import os
import sys
import time
import webbrowser

from core.log import get_logger
from desktop import account
from desktop.controller import Controller
from desktop.server import AppServer
from utils import paths, single_instance

log = get_logger("desktop")

TITLE = "Stydis"
WEBVIEW2_URL = "https://developer.microsoft.com/microsoft-edge/webview2/"
WEBVIEW2_KEY = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
LOCK_WAIT = 8.0             # a window that was just closed still waits for its bot to stop
PAGE_WAIT = 30.0
MB_YESNO, MB_WARNING, ID_YES = 0x04, 0x30, 6
SW_RESTORE = 9
FLASH_UNTIL_ACTIVE = 0x03 | 0x0C


class _Flash(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("window", ctypes.c_void_p), ("flags", ctypes.c_uint32),
                ("count", ctypes.c_uint32), ("timeout", ctypes.c_uint32)]


def message(text, flags=0):
    return ctypes.windll.user32.MessageBoxW(None, text, TITLE, flags | MB_WARNING)


def has_webview2():
    import winreg
    for root, prefix in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"), (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
                         (winreg.HKEY_CURRENT_USER, "Software")):
        try:
            with winreg.OpenKey(root, prefix + "\\" + WEBVIEW2_KEY) as key:
                if winreg.QueryValueEx(key, "pv")[0] not in ("", "0.0.0.0"):
                    return True
        except OSError:
            pass
    return False


def app_lock():
    """One window: it holds the one account. None when another window stays open."""
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            return single_instance.acquire(os.path.join(paths.user_dir(), "app.lock"))
        except single_instance.AlreadyRunning:
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.25)


def call_for_help(window):
    """A captcha waits: a sound, the window comes to the front, and its taskbar button flashes until it is the active one."""
    import winsound
    from System import Action
    form = window.native

    def to_front():
        user32, handle = ctypes.windll.user32, form.Handle.ToInt32()
        if user32.IsIconic(handle):
            user32.ShowWindow(handle, SW_RESTORE)       # also back to full size if it was
        form.TopMost = True             # Windows only lets the active program take the front; this always works
        form.TopMost = False
        form.Activate()
        user32.FlashWindowEx(ctypes.byref(_Flash(ctypes.sizeof(_Flash), handle, FLASH_UNTIL_ACTIVE, 0, 0)))

    try:
        winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
        form.BeginInvoke(Action(to_front))      # a window may only be touched from its own thread: anything else hangs
    except Exception:
        log.exception("the captcha alert failed")


def watch_first_page(window):
    """WebView2 can fail to start, for example while another program holds its files: that leaves an empty window."""
    deadline = time.monotonic() + PAGE_WAIT
    while not window.events.loaded.wait(0.2):
        if window.events.closed.is_set():
            return                      # closed before the page came: the program must not stay for this
        if time.monotonic() >= deadline:
            message("Stydis chưa hiện được giao diện. Hãy đóng cửa sổ, đợi vài giây rồi mở lại.\n\n"
                    "Nếu vẫn bị, hãy khởi động lại máy.")
            window.destroy()
            return


def run():
    if os.name != "nt":
        sys.stderr.write("The Stydis app needs Windows. Use `python main.py` instead.\n")
        return 1
    try:
        import webview
    except ImportError:
        sys.stderr.write("\n[ERROR] pywebview is missing. Install it with:  %s -m pip install -r requirements-app.txt\n\n"
                         % sys.executable)
        return 4
    if not has_webview2():
        if message("Máy này thiếu Microsoft Edge WebView2 nên Stydis chưa hiện được cửa sổ.\n\n"
                   "Mở trang tải của Microsoft ngay bây giờ?", MB_YESNO) == ID_YES:
            webbrowser.open(WEBVIEW2_URL)
        return 1
    lock = app_lock()
    if lock is None:
        message("Stydis đang mở rồi. Hãy tìm cửa sổ Stydis trên thanh tác vụ.\n\n"
                "Nếu bạn vừa đóng Stydis, hãy đợi vài giây rồi mở lại.")
        return 6

    os.makedirs(paths.DATA_DIR, exist_ok=True)
    os.chdir(paths.DATA_DIR)            # relative paths in settings.json start here, as in main.py
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    controller = Controller()
    try:
        account.encrypt_plain_token(controller.settings_file)
    except account.AccountError as exc:
        message(str(exc))
    server = AppServer(controller)
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True          # the button that saves the log
        window = webview.create_window(TITLE, server.open_url, width=1180, height=820, min_size=(420, 600),
                                       background_color="#17151A", text_select=True)
        controller.on_captcha = lambda: call_for_help(window)
        webview.start(watch_first_page, window, gui="edgechromium", private_mode=False, storage_path=os.path.join(paths.DATA_DIR, "webview"))
    finally:
        controller.stop()               # the window is closed: the bot stops with it
        server.close()
        lock.close()
    return 0
