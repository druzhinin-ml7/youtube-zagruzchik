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
ASSET_PREFIX = "YouTube-Zagruzchik"
UA = {"User-Agent": "youtube-zagruzchik-updater"}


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
    dmg = next((a for a in assets if a["name"].startswith(ASSET_PREFIX) and a["name"].endswith(".dmg")), None)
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


def install(dmg_path, app_path, pid, log_path):
    """Готовит новую версию рядом со старой и запускает замену после выхода программы."""
    parent = os.path.dirname(app_path)
    if not os.access(parent, os.W_OK) or not os.access(app_path, os.W_OK):
        raise UpdateError(f"нет прав на запись в «{parent}». Скачай новую версию вручную: {RELEASES_PAGE}")

    mount = tempfile.mkdtemp(prefix="ytz-mount-")
    staged = os.path.join(parent, ".youtube-zagruzchik-update.app")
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
if mv {q(app_path)} {q(backup)} && mv {q(staged)} {q(app_path)}; then
  rm -rf {q(backup)}
  echo "updated OK"
else
  [ ! -d {q(app_path)} ] && [ -d {q(backup)} ] && mv {q(backup)} {q(app_path)}
  echo "update FAILED, old version restored"
fi
rm -f {q(dmg_path)}
open {q(app_path)}
"""
    script_path = os.path.join(os.path.dirname(log_path), "apply-update.sh")
    with open(script_path, "w") as f:
        f.write(script)
    log = open(log_path, "a")
    subprocess.Popen(["/bin/bash", script_path], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)
