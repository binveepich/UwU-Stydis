"""The one account of the app: token and channel in settings.json. There is no list and no second account."""
import json
import os

import requests

from core.client_profile import rest_headers
from data.config import Config, _atomic_write_json
from utils import secret_box

CHECK_URL = "https://discord.com/api/v9/users/@me"


class AccountError(ValueError):
    """The message is shown to the user as it is."""


def _read(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise AccountError("Không đọc được settings.json. Tệp có thể đã bị sửa sai.") from None
    if not isinstance(data, dict):
        raise AccountError("Không đọc được settings.json. Tệp có thể đã bị sửa sai.")
    return data


def _token(data):
    """The saved token in plain text, "" when there is none or it belongs to another Windows user."""
    value = data.get("token")
    if not isinstance(value, str):
        return ""
    try:
        return secret_box.unprotect(value.strip())
    except secret_box.SecretError:
        return ""


def _write(path, token, channel):
    if not os.path.exists(path):
        Config(path)                # writes the default settings
    data = _read(path)
    try:
        data["token"], data["channel"] = secret_box.protect(token) if token else "", channel
    except secret_box.SecretError:
        raise AccountError("Không mã hóa được token trên máy này nên chưa lưu.") from None
    try:
        _atomic_write_json(path, data)
    except OSError:
        raise AccountError("Không ghi được settings.json. Hãy kiểm tra quyền của thư mục.") from None


def view(path):
    """What the page may know: never the token, not even a part of it."""
    data = _read(path)
    channel = data.get("channel")
    return {"has_token": bool(_token(data)), "channel": "" if channel is None else str(channel).strip()}


def is_complete(path):
    try:
        account = view(path)
    except AccountError:
        return False
    return account["has_token"] and account["channel"].isdigit()


def clean_token(value):
    token = str(value or "").strip().strip('"\'').strip()
    if token and (len(token) < 20 or not token.isascii() or any(c.isspace() for c in token)):
        raise AccountError("Token chưa đúng dạng. Hãy chép lại toàn bộ token, không có dấu cách.")
    return token


def save(path, token, channel):
    """Replace the account. An empty token keeps the saved one."""
    token = clean_token(token) or _token(_read(path))
    channel = str(channel or "").strip()
    if not token:
        raise AccountError("Hãy nhập token.")
    if not (channel.isascii() and channel.isdigit() and 15 <= len(channel) <= 20):
        raise AccountError("ID kênh chỉ gồm chữ số, thường dài 17 đến 20 số.")
    _write(path, token, channel)


def remove(path):
    _write(path, "", "")


def encrypt_plain_token(path):
    """A token typed into settings.json by hand is encrypted when the app starts. True when the file changed."""
    data = _read(path)
    token = data.get("token")
    if not isinstance(token, str) or not token.strip() or secret_box.is_protected(token):
        return False
    channel = data.get("channel")
    _write(path, token.strip(), "" if channel is None else str(channel).strip())
    return True


def check(path, token=""):
    """Ask Discord whether the typed (or saved) token works. Returns the account name."""
    token = clean_token(token) or _token(_read(path))
    if not token:
        raise AccountError("Hãy nhập token trước.")
    try:
        response = requests.get(CHECK_URL, headers=rest_headers(token), timeout=(5, 10))
    except requests.RequestException:
        raise AccountError("Không kết nối được với Discord. Hãy kiểm tra mạng rồi thử lại.") from None
    if response.status_code == 401:
        raise AccountError("Discord không nhận token này. Token sai hoặc đã hết hạn.")
    if not response.ok:
        raise AccountError("Discord đang trả lời lỗi (HTTP %d). Hãy thử lại sau." % response.status_code)
    try:
        return str(response.json()["username"])
    except (ValueError, KeyError, TypeError):
        raise AccountError("Discord trả lời không như mong đợi. Hãy thử lại sau.") from None
