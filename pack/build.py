"""Build the Windows app:  python pack/build.py [--out FOLDER] [--test]

Makes FOLDER/Stydis/Stydis.exe with everything it needs, and FOLDER/Stydis-<version>-<commit>.zip with its .sha256.
Needs requirements-build.txt. A build that is given to others must come from a pushed commit, because it links to its source:
--test allows anything else and says so in the package.
"""
import argparse
import getpass
import hashlib
import importlib.metadata
import os
import re
import shutil
import subprocess
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from utils.constants import BotConstants  # noqa: E402

REPOSITORY = "https://github.com/binveepich/UwU-Stydis"
WEBVIEW2 = "https://www.nuget.org/packages/Microsoft.Web.WebView2"
SOURCE_FOLDERS = ("core", "data", "desktop", "discum", "modules", "utils", "web")
PRIVATE_FILES = {"settings.json", "tokens.txt", "channels.txt", "state.json", "app.json", "dm_channels.json"}

GUIDE = """STYDIS {version}

Mở Stydis.exe để bắt đầu. Hãy giữ nguyên cả thư mục này: Stydis.exe cần các tệp đi kèm.

- Nếu Windows báo "Windows protected your PC": ứng dụng chưa có chữ ký số nên Windows chưa biết nó.
  Chỉ bấm "More info" rồi "Run anyway" khi bạn tải từ {repository}
- Tài khoản và cài đặt nằm ở %LOCALAPPDATA%\\UwU-Stydis, không nằm trong thư mục này.
  Muốn cập nhật: đóng Stydis, xóa thư mục cũ, giải nén bản mới. Tài khoản và cài đặt vẫn còn.
  Muốn gỡ hẳn: xóa cả thư mục này và thư mục %LOCALAPPDATA%\\UwU-Stydis.
- Discord cấm tự động hóa tài khoản người dùng. Tài khoản dùng với Stydis có thể bị khóa.

Stydis is free software under the GNU GPL version 3, see LICENSE.txt.
Source code of this build: {source}
Licenses of the included components: the folder "licenses".
"""


def git(*args):
    result = subprocess.run(["git", "-C", ROOT, "-c", "core.quotePath=false", *args], capture_output=True, text=True, encoding="utf-8")
    return result.stdout.strip() if result.returncode == 0 else None


def find_commit():
    """The commit of these files. None when they are changed, not in a clone, or the commit is not published."""
    if git("rev-parse", "--show-prefix") != "" or git("status", "--porcelain", "--untracked-files=all") != "":
        return None
    # git status is silent about ignored files, but these would be packed as well
    others = git("ls-files", "--others", "--", *SOURCE_FOLDERS)
    if others is None or any(name.startswith("web/") and "__pycache__" not in name or name.endswith(".py")
                             for name in others.splitlines()):
        return None
    return git("rev-parse", "HEAD") if git("branch", "--remotes", "--contains", "HEAD") else None


def own_modules():
    """The import name of every Python file the app is made of."""
    names = ["main"]
    for top in SOURCE_FOLDERS:
        for folder, _dirs, files in os.walk(os.path.join(ROOT, top)):
            package = os.path.relpath(folder, ROOT).replace(os.sep, ".")
            names += [package if name == "__init__.py" else package + "." + name[:-3] for name in files if name.endswith(".py")]
    return sorted(names)


def missing_modules(app):
    """PyInstaller leaves out what it does not find without an error, and the bot would only fail when it needs it."""
    packed = {name.split("/", 1)[1] for name, _data in contents(app) if name.startswith("Stydis.exe/")}
    return [name for name in own_modules() if name not in packed]


def version_file(folder):
    """The details Windows shows for Stydis.exe."""
    numbers = tuple(int(n) for n in BotConstants.VERSION.split(".")) + (0,)
    fields = {"ProductName": "Stydis", "FileDescription": "Stydis", "OriginalFilename": "Stydis.exe",
              "FileVersion": BotConstants.VERSION, "ProductVersion": BotConstants.VERSION, "LegalCopyright": "GNU GPL v3"}
    strings = ", ".join("StringStruct(%r, %r)" % item for item in fields.items())
    path = os.path.join(folder, "version.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("VSVersionInfo(ffi=FixedFileInfo(filevers=%r, prodvers=%r), kids=[StringFileInfo([StringTable('040904B0', [%s])]), "
                "VarFileInfo([VarStruct('Translation', [1033, 1200])])])" % (numbers, numbers, strings))
    return path


def shipped_packages():
    """The installed packages the app needs, with everything they need themselves."""
    from packaging.requirements import Requirement
    names, todo = {}, []
    for file in ("requirements.txt", "requirements-app.txt"):
        with open(os.path.join(ROOT, file), encoding="utf-8") as f:
            todo += [line.strip() for line in f if line.strip() and not line.startswith(("-", "#"))]
    while todo:
        need = Requirement(todo.pop())
        if need.marker is not None and not need.marker.evaluate({"extra": ""}):
            continue
        package = importlib.metadata.distribution(need.name)
        if package.name.lower() not in names:
            names[package.name.lower()] = package
            todo += package.requires or []
    return sorted(names.values(), key=lambda package: package.name.lower())


def copy_licenses(target):
    os.makedirs(target)
    lines = ["Components in this package. Their license files are in this folder.", ""]
    shutil.copytree(os.path.join(HERE, "licenses"), target, dirs_exist_ok=True)     # what the packages do not bring along
    without = []
    for package in shipped_packages() + [importlib.metadata.distribution("pyinstaller")]:
        meta = package.metadata
        kind = meta.get("License-Expression") or (meta.get("License") or "").strip().split("\n")[0]
        kind = {"proxy_tools": "BSD-2-Clause"}.get(package.name) or kind or "; ".join(c.split(" :: ")[-1] for c in meta.get_all("Classifier", []) if c.startswith("License"))
        lines.append("%s %s | %s | https://pypi.org/project/%s/" % (package.name, package.version, kind or "see its page", package.name))
        for file in package.files or []:
            if re.match(r"(licen[sc]e|copying|notice|authors)", file.name, re.I) and ".dist-info" in str(file):
                shutil.copyfile(package.locate_file(file), os.path.join(target, "%s-%s" % (package.name, file.name)))
        if not any(re.match(re.escape(package.name) + r"-(licen[sc]e|copying)", name, re.I) for name in os.listdir(target)):
            without.append(package.name)
    if without:
        sys.exit("STOPPED, no license text (add it to pack/licenses): " + ", ".join(without))
    shutil.copyfile(os.path.join(sys.base_prefix, "LICENSE.txt"), os.path.join(target, "Python-LICENSE.txt"))
    lines += ["Python %s | PSF-2.0 | https://www.python.org/" % sys.version.split()[0],
              "OpenSSL, expat, libffi, zlib, libmpdec and others inside Python | see Python-bundled-software.txt",
              "Microsoft WebView2 SDK | BSD-3-Clause | " + WEBVIEW2,
              "discum 1.4.1 (changed for Stydis) | MIT | https://pypi.org/project/discum/",
              "Lucide icons, Be Vietnam Pro font | see _internal/web/static"]
    with open(os.path.join(target, "COMPONENTS.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def contents(app):
    """(name, bytes) of every file, and of every module packed inside Stydis.exe."""
    from PyInstaller.archive.readers import CArchiveReader
    for folder, _dirs, files in os.walk(app):
        for name in files:
            path = os.path.join(folder, name)
            with open(path, "rb") as f:
                yield os.path.relpath(path, app), f.read()
    archive = CArchiveReader(os.path.join(app, "Stydis.exe"))
    for name in archive.toc:
        if name.endswith(".pyz"):
            modules = archive.open_embedded_archive(name)
            for module in modules.toc:
                data = modules.extract(module, raw=True)
                yield "Stydis.exe/" + module, data or b""
        else:
            yield "Stydis.exe/" + name, archive.extract(name)


def private_content(app, terms=None):
    """What must never be in the package: files of a user, and the name or home folder of the person who builds."""
    if terms is None:
        terms = {os.path.expanduser("~"), getpass.getuser(), git("config", "user.email") or ""}
    texts = {form for t in terms if len(t) > 3 for form in (t, t.replace("\\", "/"), t.replace("\\", "\\\\"))}
    terms = [text.encode(c).lower() for text in texts for c in ("utf-8", "utf-16-le")]      # as the data: ASCII letters only
    found = []
    for name, data in contents(app):
        if os.path.basename(name).lower() in PRIVATE_FILES or any(t in data.lower() for t in terms):
            found.append(name)
    return found


def make_zip(app, path):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for folder, _dirs, files in sorted(os.walk(app)):
            for name in sorted(files):
                full = os.path.join(folder, name)
                z.write(full, os.path.join("Stydis", os.path.relpath(full, app)))
    with open(path, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    with open(path + ".sha256", "w", encoding="ascii") as f:
        f.write("%s  %s\n" % (digest, os.path.basename(path)))
    return digest


def main():
    parser = argparse.ArgumentParser(description="Build Stydis.exe")
    parser.add_argument("--out", default=os.path.join(ROOT, "dist"), help="folder for the result (default: dist)")
    parser.add_argument("--test", action="store_true", help="allow files that are not committed")
    args = parser.parse_args()
    if os.name != "nt":
        sys.exit("The app can only be built on Windows.")
    commit = find_commit()
    if commit is None and not args.test:
        sys.exit("Commit and push all files first, and remove other files from the source folders: the package links to "
                 "its source code. Use --test for a build of your own.")

    out = os.path.abspath(args.out)
    app, work = os.path.join(out, "Stydis"), os.path.join(out, "work")
    for old in (app, work):
        shutil.rmtree(old, ignore_errors=True)
    if os.path.exists(app):
        sys.exit("%s is in use. Close Stydis first." % app)
    os.makedirs(work)
    env = dict(os.environ, STYDIS_VERSION_FILE=version_file(work))
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN", "--distpath", out,
                    "--workpath", work, os.path.join(HERE, "stydis.spec")], check=True, env=env, cwd=work)

    shutil.copyfile(os.path.join(ROOT, "LICENSE"), os.path.join(app, "LICENSE.txt"))
    shutil.copyfile(os.path.join(HERE, "Stydis.exe.config"), os.path.join(app, "Stydis.exe.config"))
    copy_licenses(os.path.join(app, "licenses"))
    source = "%s/tree/%s" % (REPOSITORY, commit) if commit else REPOSITORY + " (test build with changes that are not published)"
    with open(os.path.join(app, "HUONG-DAN.txt"), "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(GUIDE.format(version=BotConstants.VERSION, repository=REPOSITORY, source=source))

    missing = missing_modules(app)
    if missing:
        sys.exit("STOPPED, missing in Stydis.exe: " + ", ".join(missing))
    found = private_content(app)
    if found:
        sys.exit("STOPPED, private data in the package: " + ", ".join(found))
    shutil.rmtree(work, ignore_errors=True)
    path = os.path.join(out, "Stydis-%s-%s.zip" % (BotConstants.VERSION, commit[:7] if commit else "test"))
    print("%s\nsha256 %s\n%.1f MB" % (path, make_zip(app, path), os.path.getsize(path) / 1e6))


if __name__ == "__main__":
    main()
