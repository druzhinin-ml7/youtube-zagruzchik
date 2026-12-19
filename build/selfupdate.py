"""Обновление самой программы из релизов GitHub.

1. check()    — спрашивает у GitHub последний релиз и сравнивает версии.
2. download() — скачивает DMG и сверяет SHA-256.
3. install()  — достаёт .app из DMG, кладёт рядом со старым и запускает
                маленький скрипт: он ждёт, пока программа закроется,
                меняет старую версию на новую и открывает её.
"""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.request

GITHUB_REPO = "druzhinin-ml7/youtube-zagruzchik"
LATEST_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
ASSET_PREFIX = "YouSave"
OLD_ASSET_PREFIX = "YouTube-Zagruzchik"   # так файл назывался до 1.3.4 — старые версии ищут его по этому имени
APP_FILE = "YouSave.app"
UA = {"User-Agent": "yousave-updater"}


class UpdateError(Exception):
    pass


def parse_version(text):
    nums = [int(x) for x in re.findall(r"\d+", text or "")[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def current_app_path():
    """Путь к .app, из которого запущена программа (None при запуске из исходников)."""
    if not getattr(sys, "frozen", False):
        return None
    path = os.path.realpath(sys.executable)
    for _ in range(3):  # .../X.app/Contents/MacOS/X → .../X.app
        path = os.path.dirname(path)
    return path if path.endswith(".app") else None


def _translocated_source(app_path):
    """Если macOS запустила программу из временной папки (AppTranslocation) — откуда на самом деле
    (например, «/Volumes/YouSave/YouSave.app» с установочного диска)."""
    if not app_path or "/AppTranslocation/" not in app_path:
        return None
    root = app_path.split("/AppTranslocation/", 1)[0] + "/AppTranslocation/" + \
        app_path.split("/AppTranslocation/", 1)[1].split("/", 1)[0]
    out = subprocess.run(["/sbin/mount"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if " on " in line and line.split(" on ", 1)[1].startswith(root + " ("):
            return line.split(" on ", 1)[0]
    return None


def _writable(path):
    return os.access(os.path.dirname(path), os.W_OK) and (not os.path.exists(path) or os.access(path, os.W_OK))


def install_target(app_path):
    """Куда ставить новую версию. Обычно — на место текущей. Но если программу открыли прямо
    с установочного диска (DMG) или macOS запустила её из временной папки, ставим в «Программы»."""
    if not app_path:
        return None
    src = _translocated_source(app_path)
    running_from = src or app_path
    if "/AppTranslocation/" not in app_path and not running_from.startswith("/Volumes/") and _writable(app_path):
        return app_path
    name = os.path.basename(running_from)
    for base in ("/Applications", os.path.expanduser("~/Applications")):
        cand = os.path.join(base, name)
        if os.path.isdir(cand) and _writable(cand):
            return cand
    cand = os.path.join("/Applications", name)
    return cand if _writable(cand) else None


def rename_target(app_path):
    """Программа называлась «YouTube Загрузчик.app». Если она лежит под старым именем в обычной папке,
    куда можно писать, — вернёт новый путь «…/YouSave.app». Иначе None."""
    if not app_path or os.path.basename(app_path) == APP_FILE:
        return None
    if "/AppTranslocation/" in app_path or app_path.startswith("/Volumes/"):
        return None
    new = os.path.join(os.path.dirname(app_path), APP_FILE)
    if os.path.exists(new) or not _writable(app_path):
        return None
    return new


def migrate_name(app_path, pid, log_path=None):
    """Один раз после обновления: переименовать себя в YouSave.app и открыться заново уже под новым именем.
    True — переименовали, текущей программе надо сразу выйти."""
    new = rename_target(app_path)
    if not new:
        return False
    try:
        os.rename(app_path, new)
    except OSError:
        return False
    q = shlex.quote
    script = f"while kill -0 {pid} 2>/dev/null; do sleep 0.2; done; open {q(new)}"
    out = open(log_path, "a") if log_path else subprocess.DEVNULL
    subprocess.Popen(["/bin/bash", "-c", script], stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
    return True


def _get(url, ctx, timeout=30):
    req = urllib.request.Request(url, headers={**UA, "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(req, context=ctx, timeout=timeout)


def check(current_version, ctx):
    """Вернёт описание новой версии или None, если обновляться не нужно."""
    with _get(LATEST_API, ctx, timeout=15) as r:
        data = json.load(r)
    tag = data.get("tag_name", "")
    if parse_version(tag) <= parse_version(current_version):
        return None
    assets = data.get("assets") or []
    dmg = next((a for p in (ASSET_PREFIX, OLD_ASSET_PREFIX) for a in assets
                if a["name"].startswith(p) and a["name"].endswith(".dmg")), None)
    if not dmg:
        return None
    sums = next((a for a in assets if a["name"] == "SHA256SUMS"), None)
    return {
        "version": tag.lstrip("v"),
        "notes": (data.get("body") or "").strip(),
        "dmg_name": dmg["name"],
        "dmg_url": dmg["browser_download_url"],
        "size": dmg.get("size") or 0,
        "digest": dmg.get("digest") or "",
        "sums_url": sums["browser_download_url"] if sums else None,
    }


def _expected_sha256(info, ctx):
    if info["digest"].startswith("sha256:"):
        return info["digest"].split(":", 1)[1].lower()
    if info["sums_url"]:
        with _get(info["sums_url"], ctx) as r:
            for line in r.read().decode().splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1].lstrip("*") == info["dmg_name"]:
                    return parts[0].lower()
    raise UpdateError("в релизе нет контрольной суммы — обновление отменено")


def download(info, ctx, workdir, progress=None, cancelled=None):
    expected = _expected_sha256(info, ctx)
    os.makedirs(workdir, exist_ok=True)
    path = os.path.join(workdir, info["dmg_name"])
    h = hashlib.sha256()
    done = 0
    with _get(info["dmg_url"], ctx, timeout=60) as r, open(path, "wb") as f:
        total = int(r.headers.get("Content-Length") or info["size"] or 0)
        while True:
            if cancelled and cancelled():
                raise UpdateError("отменено")
            chunk = r.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    if h.hexdigest() != expected:
        os.remove(path)
        raise UpdateError("контрольная сумма не совпала — файл повреждён, обновление отменено")
    return path


def _run(*cmd):
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise UpdateError(f"{os.path.basename(cmd[0])}: {(res.stderr or res.stdout).strip()[:200]}")
    return res.stdout


def install(dmg_path, running_app, pid, log_path):
    """Готовит новую версию рядом со старой и запускает замену после выхода программы."""
    app_path = install_target(running_app)
    if not app_path:
        raise UpdateError(f"некуда поставить новую версию — нет прав на запись в «Программы». "
                          f"Скачай её вручную: {RELEASES_PAGE}")
    parent = os.path.dirname(app_path)
    # программу открыли прямо с установочного диска — после обновления этот диск отключим
    src = _translocated_source(running_app) or running_app
    old_volume = "/".join(src.split("/")[:3]) if src.startswith("/Volumes/") else ""

    mount = tempfile.mkdtemp(prefix="ytz-mount-")
    staged = os.path.join(parent, ".yousave-update.app")
    try:
        _run("/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen",
             "-mountpoint", mount, dmg_path)
        try:
            apps = [n for n in os.listdir(mount) if n.endswith(".app")]
            if not apps:
                raise UpdateError("в DMG нет приложения")
            if os.path.exists(staged):
                shutil.rmtree(staged)
            _run("/usr/bin/ditto", os.path.join(mount, apps[0]), staged)
        finally:
            subprocess.run(["/usr/bin/hdiutil", "detach", "-quiet", mount], capture_output=True)
    finally:
        try:
            os.rmdir(mount)
        except OSError:
            pass

    subprocess.run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", staged], capture_output=True)
    _run("/usr/bin/codesign", "--verify", "--deep", staged)

    q = shlex.quote
    backup = app_path + ".old"
    script = f"""#!/bin/bash
while kill -0 {pid} 2>/dev/null; do sleep 0.3; done
rm -rf {q(backup)}
ok=1
if [ -d {q(app_path)} ]; then mv {q(app_path)} {q(backup)} || ok=0; fi
if [ $ok = 1 ] && mv {q(staged)} {q(app_path)}; then
  rm -rf {q(backup)}
  echo "updated OK: {app_path}"
else
  [ ! -d {q(app_path)} ] && [ -d {q(backup)} ] && mv {q(backup)} {q(app_path)}
  echo "update FAILED, old version restored"
fi
rm -f {q(dmg_path)}
{f"/usr/bin/hdiutil detach -quiet {q(old_volume)} || true" if old_volume else ""}
open {q(app_path)}
"""
    script_path = os.path.join(os.path.dirname(log_path), "apply-update.sh")
    with open(script_path, "w") as f:
        f.write(script)
    log = open(log_path, "a")
    subprocess.Popen(["/bin/bash", script_path], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
