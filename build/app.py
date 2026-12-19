#!/usr/bin/env python3
"""YouSave (раньше «YouTube Загрузчик») — музыка в MP3 и видео в MP4 с YouTube.

Самодостаточная версия: Python, yt-dlp, ffmpeg и Deno лежат внутри приложения.
"""

import hashlib
import json
import os
import collections
import queue
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime
import urllib.request

APP_NAME = "YouSave"
APP_VERSION = "1.3.4"
SUPPORT_DIR = os.path.expanduser("~/Library/Application Support/YouTube Downloader")
SETTINGS_PATH = os.path.join(SUPPORT_DIR, "settings.json")
WORK_DIR = os.path.expanduser("~/Library/Caches/YouTube Downloader/work")
UPDATED_YTDLP = os.path.join(SUPPORT_DIR, "yt-dlp.zip")
YTDLP_RELEASE = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"


# --- если пользователь обновил yt-dlp из программы, берём свежую версию ---
STAGED_YTDLP = UPDATED_YTDLP + ".new"   # скачан, но включится только при следующем запуске
YTDLP_CHECK_EVERY = 3 * 24 * 3600          # сама проверяет модуль YouTube раз в 3 дня


def _load_yt_dlp():
    # новый модуль подменяем только до его загрузки: менять файл, из которого уже идёт работа, нельзя
    if os.path.isfile(STAGED_YTDLP):
        try:
            os.replace(STAGED_YTDLP, UPDATED_YTDLP)
        except OSError:
            pass
    if os.path.isfile(UPDATED_YTDLP):
        sys.path.insert(0, UPDATED_YTDLP)
        try:
            import yt_dlp  # noqa: F401
            return
        except Exception:
            sys.path.remove(UPDATED_YTDLP)
            for name in [m for m in sys.modules if m == "yt_dlp" or m.startswith("yt_dlp.")]:
                del sys.modules[name]
    import yt_dlp  # noqa: F401


_load_yt_dlp()
import yt_dlp  # noqa: E402

import webview  # noqa: E402

import engine  # noqa: E402
import selfupdate  # noqa: E402


def bundled_bin_dir():
    """Папка с ffmpeg/ffprobe/deno: внутри .app или рядом со скриптом при разработке."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, "bin")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "deps")


BIN = bundled_bin_dir()
FFMPEG_DIR = BIN
DENO = os.path.join(BIN, "deno")
HISTORY_PATH = os.path.join(SUPPORT_DIR, "history.json")
HISTORY_MAX = 500

MODES = {
    "mp3": {"qualities": engine.QUALITIES_MP3, "folder": os.path.expanduser("~/Music/YouTube MP3")},
    "mp4": {"qualities": engine.QUALITIES_MP4, "folder": os.path.expanduser("~/Movies/YouTube")},
}
OLD_MODE_NAMES = {"Музыка (MP3)": "mp3", "Видео (MP4)": "mp4"}


def ui_dir():
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "ui")


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        os.makedirs(SUPPORT_DIR, exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def latest_ytdlp_version():
    """Номер последней версии yt-dlp на GitHub (без скачивания самого модуля)."""
    req = urllib.request.Request("https://github.com/yt-dlp/yt-dlp/releases/latest",
                                 headers={"User-Agent": "yt-downloader-app"}, method="HEAD")
    with urllib.request.urlopen(req, context=ssl_context(), timeout=30) as r:
        url = r.geturl()
    return url.rstrip("/").rsplit("/tag/", 1)[1] if "/tag/" in url else None


def zip_version(path):
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            src = z.read("yt_dlp/version.py").decode()
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    for line in src.splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("'\"")
    return None


def update_yt_dlp():
    """Скачивает официальную свежую сборку yt-dlp и проверяет её контрольную сумму.
    Файл кладётся рядом и включается при следующем запуске программы."""
    ctx = ssl_context()

    def fetch(name):
        req = urllib.request.Request(YTDLP_RELEASE + name, headers={"User-Agent": "yt-downloader-app"})
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            return r.read()

    sums = fetch("SHA2-256SUMS").decode()
    expected = next((ln.split()[0] for ln in sums.splitlines() if ln.strip().endswith(" yt-dlp")), None)
    data = fetch("yt-dlp")
    if not expected or hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError("контрольная сумма не совпала")
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    tmp = UPDATED_YTDLP + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    v = zip_version(tmp)
    if not v:
        os.remove(tmp)
        raise RuntimeError("скачанный модуль повреждён")
    if v == yt_dlp.version.__version__:
        os.remove(tmp)          # такой уже работает — ничего не меняем
    else:
        os.replace(tmp, STAGED_YTDLP)
    return v




# ---------------------------------------------------------------- история

def load_history():
    try:
        with open(HISTORY_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_history(items):
    try:
        os.makedirs(SUPPORT_DIR, exist_ok=True)
        tmp = HISTORY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items[:HISTORY_MAX], f, ensure_ascii=False, indent=1)
        os.replace(tmp, HISTORY_PATH)
    except OSError:
        pass


# ---------------------------------------------------------------- связь окна и движка

ERROR_LOG = os.path.join(SUPPORT_DIR, "errors.log")


def write_error_log(job, raw):
    """Ошибки — в файл (~/Library/Application Support/YouTube Downloader/errors.log), чтобы потом разобраться."""
    try:
        os.makedirs(SUPPORT_DIR, exist_ok=True)
        if os.path.exists(ERROR_LOG) and os.path.getsize(ERROR_LOG) > 512 * 1024:
            os.replace(ERROR_LOG, ERROR_LOG + ".old")
        with open(ERROR_LOG, "a", encoding="utf-8") as f:
            when = time.strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"{when}  v{APP_VERSION}  {getattr(job, 'url', '') or '-'}\n    {raw}\n")
    except OSError:
        pass


class Controller:
    """Вся логика программы. Окно (ui/index.html) зовёт методы Api, а сюда приходят события движка."""

    def __init__(self):
        self.window = None
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.pending = collections.deque()
        self.items = []                 # очередь для показа: {id, label, status, note}
        self.next_id = 1
        self.queue_running = False
        self.task = None                # "ytdlp" | "app" — обновления
        self.batch = None
        self.volumes = []
        self.app_update = None
        self.ticker_gen = 0
        self.queue_gen = 0              # номер текущего запуска очереди; после «Отменить» растёт
        self.current = {"pct": 0, "text": "", "busy": False, "indeterminate": False}
        self.last_push = 0.0
        self.rescued = []               # готовые файлы, которые не записались на отключённые наушники
        self.rescue_wait = False        # ждём, пока наушники подключат обратно
        self.settings = self._migrate(load_settings())
        self.ytdlp_staged = zip_version(STAGED_YTDLP)
        self.history = load_history()
        self.engine = engine.Engine(FFMPEG_DIR, DENO, WORK_DIR, self.on_engine, self.cancel)

    # ---------- настройки ----------
    @staticmethod
    def _migrate(st):
        """Настройки версий ≤1.2 хранились с ключами «Музыка (MP3)»."""
        for old, new in OLD_MODE_NAMES.items():
            for key in ("quality", "folder"):
                if f"{key}:{old}" in st and f"{key}:{new}" not in st:
                    st[f"{key}:{new}"] = st.pop(f"{key}:{old}")
        st["mode"] = OLD_MODE_NAMES.get(st.get("mode"), st.get("mode"))
        if st.get("mode") not in MODES:
            st["mode"] = "mp3"
        return st

    def opt(self, key, mode=None):
        st = self.settings
        mode = mode or st["mode"]
        if key == "quality":
            q = st.get(f"quality:{mode}")
            return q if q in MODES[mode]["qualities"] else MODES[mode]["qualities"][0]
        if key == "folder":
            return st.get(f"folder:{mode}") or MODES[mode]["folder"]
        defaults = {"split": False, "loud": False, "clean": True, "playlist": False}
        return st.get(key, defaults.get(key))

    def set_opt(self, key, value):
        st = self.settings
        if key in ("quality", "folder"):
            st[f"{key}:{st['mode']}"] = value
        elif key == "mode" and value in MODES:
            st["mode"] = value
        elif key in ("split", "loud", "clean", "playlist"):
            st[key] = bool(value)
        elif key == "theme" and value in ("light", "dark"):
            st["theme"] = value
        save_settings(st)
        self.push("state", self.state())

    # ---------- окно ----------
    def push(self, kind, data=None):
        w = self.window
        if not w:
            return
        try:
            w.run_js(f"window.onPy && window.onPy({json.dumps([kind, data], ensure_ascii=False)})")
        except Exception:  # noqa: BLE001 — окно закрывается
            pass

    def toast(self, text, kind="info"):
        self.push("toast", {"text": text, "kind": kind})

    def state(self):
        mode = self.settings["mode"]
        folder = self.opt("folder")
        with self.lock:
            waiting = len(self.pending)
        return {
            "version": APP_VERSION, "ytdlp": yt_dlp.version.__version__, "ytdlpStaged": self.ytdlp_staged,
            "mode": mode, "qualities": MODES[mode]["qualities"], "quality": self.opt("quality"),
            "folder": folder, "folderShort": self.short_path(folder),
            "folderProblem": self.folder_problem(folder),
            "split": self.opt("split"), "loud": self.opt("loud"), "clean": self.opt("clean"),
            "playlist": self.opt("playlist"), "theme": self.settings.get("theme", "light"),
            "volumes": [{"name": n, "path": p, "free": f, "freeText": engine.fmt_size(f),
                         "total": self.disk_total(p), "here": self.is_on(folder, p)}
                        for n, p, f in self.volumes],
            "running": self.queue_running, "task": self.task, "waiting": waiting,
            "items": self.items[-30:], "current": self.current,
            "appUpdate": self.app_update, "historyCount": len(self.history),
            "leftovers": None,  # остатки теперь убираются сами (auto_clean)
        }

    @staticmethod
    def short_path(p):
        home = os.path.expanduser("~")
        if p.startswith("/Volumes/"):
            return p[len("/Volumes/"):]
        return "~" + p[len(home):] if p.startswith(home) else p

    @staticmethod
    def disk_total(path):
        try:
            return shutil_disk(path).total
        except OSError:
            return 0

    @staticmethod
    def is_on(folder, vol):
        folder = os.path.normpath(folder)
        return folder == vol or folder.startswith(vol + os.sep)

    @staticmethod
    def folder_problem(folder):
        parts = os.path.normpath(folder).split(os.sep)
        if len(parts) >= 3 and parts[1] == "Volumes" and not os.path.ismount(os.sep.join(parts[:3])):
            return f"«{parts[2]}» не подключены — подключи их или выбери другую папку"
        return None

    def leftovers_info(self, folder):
        found = engine.scan_leftovers(folder) if not self.queue_running else []
        if not found:
            return None
        return {"count": len(found), "size": engine.fmt_size(sum(s for _, s in found))}

    # ---------- очередь ----------
    def submit(self, text, cut_from="", cut_to="", to_downloads=False):
        text = (text or "").strip()
        if not text:
            return {"error": "Вставь ссылку на видео или напиши название песни"}
        urls = engine.find_urls(text)
        if not urls:
            return {"search": text}
        return self.add(urls, [], cut_from, cut_to, to_downloads)

    def add(self, urls, labels=None, cut_from="", cut_to="", to_downloads=False):
        if self.task:
            return {"error": "Подожди — идёт обновление"}
        try:
            a, b = engine.parse_time(cut_from), engine.parse_time(cut_to)
        except ValueError as e:
            return {"error": f"Не понимаю время «{e}». Пиши так: 1:30 или 1:02:03"}
        if a is not None and b is not None and b <= a:
            return {"error": "Конец отрезка должен быть позже начала"}
        folder = os.path.expanduser("~/Downloads") if to_downloads else self.opt("folder")
        if engine.volume_missing(folder):
            return {"ask": "nofolder", "device": os.path.basename(engine.volume_of(folder))}
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            return {"error": f"Не могу создать папку: {e}"}
        mode = self.settings["mode"]
        labels = list(labels or [])
        jobs = []
        for i, url in enumerate(urls):
            job = engine.Job(url=url, mode=mode, quality=self.opt("quality"), folder=folder,  # noqa: E501
                             playlist=self.opt("playlist"), split=self.opt("split"), loud=self.opt("loud"),
                             clean=self.opt("clean"), cut_start=a or None, cut_end=b,
                             label=labels[i] if i < len(labels) else "")
            job.id = self.next_id
            self.next_id += 1
            self.items.append({"id": job.id, "label": job.label or url, "status": "waiting", "note": "",
                               "mode": mode})
            jobs.append(job)
        with self.lock:
            self.pending.extend(jobs)
            start = not self.queue_running
            self.queue_running = True
        if start:
            self.cancel.clear()
            self.batch = {"saved": [], "existing": 0, "failed": 0}
            self.set_current(0, "Открываю ссылку…", busy=True)
            threading.Thread(target=self.run_queue, args=(self.queue_gen,), daemon=True).start()
        self.push("state", self.state())
        return {"ok": True, "added": len(jobs)}

    def run_queue(self, gen):
        threading.current_thread().ytz_gen = gen
        while True:
            with self.lock:
                if gen != self.queue_gen:
                    return              # очередь остановили кнопкой «Отменить»
                if self.cancel.is_set():
                    for j in self.pending:
                        self.item(j.id, status="cancelled", note="отменено")
                    self.pending.clear()
                if not self.pending:
                    self.queue_running = False
                    break
                job = self.pending.popleft()
            self.cur_job = job
            self.cur_title = job.label or ""
            self.item(job.id, status="active", note="")
            self.set_current(0, "", busy=True, indeterminate=True, stage="dl", action="Открываю ссылку")
            try:
                code, saved, existing, rescued = self.engine.run(job)
            except Exception as e:  # noqa: BLE001
                job.last_error, job.last_error_raw = engine.explain_error(str(e)), str(e)
                write_error_log(job, str(e))
                code, saved, existing, rescued = 1, [], [], []
            if gen != self.queue_gen:
                return                  # отменили, пока скачивалось: результат не нужен
            self.stop_ticker()
            self.job_done(job, code, saved, existing, rescued)
        self.finish()

    def item(self, job_id, **kw):
        for it in self.items:
            if it["id"] == job_id:
                it.update(kw)
                self.push("item", it)
                return

    def job_done(self, job, code, saved, existing, rescued=()):
        b = self.batch
        if rescued:
            for r in rescued:
                r["job"] = job
            self.rescued += rescued
            self.item(job.id, status="paused", label=rescued[0]["title"] or job.label,
                      note=f"«{rescued[0]['device']}» отключены — файл скачан и ждёт, куда сохранить")
            self.ask_rescue()
            if not saved:
                return
        b["saved"] += saved
        b["existing"] += len(existing)
        if saved:
            names = [os.path.basename(p) for p, _, _ in saved]
            label = saved[0][1] or names[0]
            note = "сохранено" if len(names) == 1 else f"сохранено файлов: {len(names)}"
            if os.path.isdir(saved[0][0]):
                n = len([f for f in os.listdir(saved[0][0]) if f.endswith(".mp3")])
                note = f"разделено на {n} треков"
            if not saved[0][0].startswith(job.folder):
                note += " · в «Загрузки» (на наушниках не хватило места)"
            self.item(job.id, status="done", label=label, note=note, path=saved[0][0])
            self.add_history(job, saved)
        elif code == -1:
            self.item(job.id, status="cancelled", note="отменено")
        elif existing:
            self.item(job.id, status="exists", note="уже есть в папке — не скачивал",
                      label=os.path.basename(existing[0]), path=existing[0])
        else:
            b["failed"] += 1
            note = getattr(job, "last_error", "") or "Не получилось скачать. Попробуйте ещё раз."
            b["last_error"] = note
            self.item(job.id, status="error", note=note, detail=getattr(job, "last_error_raw", "") or "")

    def finish(self):
        b = self.batch or {"saved": [], "existing": 0, "failed": 0}
        n, e, failed = len(b["saved"]), b["existing"], b["failed"]
        cancelled = self.cancel.is_set()
        self.cancel.clear()
        if cancelled:
            text = f"Отменено. Успело сохраниться: {n}" if n else "Отменено"
        elif n:
            path = b["saved"][0][0]
            where = self.short_path(os.path.dirname(path))
            name = os.path.splitext(os.path.basename(path))[0]
            text = (f"«{name}» — сохранено в «{where}»" if n == 1
                    else f"Сохранено файлов: {n} — в «{where}»")
            if e:
                text += f" · уже были: {e}"
            if failed:
                text += f" · не получилось: {failed}"
        elif e:
            text = "Это уже есть в папке — заново не скачивал"
        elif self.rescued:
            text = "Наушники отключились — скачанное ждёт, куда его сохранить"
        else:
            text = b.get("last_error") or "Не получилось скачать. Попробуйте ещё раз."
        self.current = {"pct": 100 if n or e else 0, "text": text, "busy": False, "indeterminate": False,
                        "done": True, "ok": bool(n or e) and not cancelled}
        self.push("state", self.state())
        if not cancelled:
            if n:
                first = os.path.basename(b["saved"][0][0])
                msg = f"Сохранено: {first}" if n == 1 else f"Сохранено файлов: {n}"
            elif self.rescued:
                msg = "Наушники отключились — выберите, куда сохранить"
            else:
                msg = "Уже было в папке" if e else "Не получилось скачать"
            engine.notify(APP_NAME, msg)
        self.auto_clean()

    def auto_clean(self, folder=None):
        """Сама убирает в Корзину остатки прерванных загрузок (картинки, .webm, .part) —
        только те, рядом с которыми уже лежит готовая песня/видео с тем же именем."""
        if self.queue_running:
            return
        folder = folder or self.opt("folder")
        try:
            found = engine.scan_leftovers(folder)
            n = engine.move_to_trash([p for p, _ in found]) if found else 0
        except Exception:  # noqa: BLE001
            return
        if n:
            self.toast(f"Убрала лишние файлы от прерванных загрузок: {n} (в Корзину)", "ok")

    def stop(self):
        """«Отменить» — останавливаем сразу: окно больше не ждёт, пока yt-dlp сам заметит отмену."""
        if self.queue_running:
            with self.lock:
                self.queue_gen += 1                 # старая загрузка дальше ничего не покажет и не сохранит
                self.cancel.set()                   # её флаг — она бросит работу при первой возможности
                self.cancel = threading.Event()     # новый флаг для следующих загрузок
                self.engine.cancel = self.cancel
                dropped = list(self.pending)
                self.pending.clear()
                job = getattr(self, "cur_job", None)
                self.queue_running = False
            self.stop_ticker()
            engine.kill_helpers()                   # перекодирование MP3 / склейку видео — прямо сейчас
            for j in ([job] if job else []) + dropped:
                self.item(j.id, status="cancelled", note="остановлено")
            n = len((self.batch or {}).get("saved", []))
            self.current = {"pct": 0, "busy": False, "indeterminate": False, "done": True, "ok": False,
                            "cancelled": True,
                            "text": f"Успело сохраниться: {n}" if n else "Ничего не сохранено"}
            self.push("state", self.state())
        elif self.task:
            self.cancel.set()
            self.set_current(self.current.get("pct", 0), "Останавливаю…", busy=True)

    def clear_finished(self):
        self.items = [i for i in self.items if i["status"] in ("waiting", "active")]
        self.push("state", self.state())

    # ---------- события движка ----------
    def on_engine(self, kind, data):
        gen = getattr(threading.current_thread(), "ytz_gen", None)
        if gen is not None and gen != self.queue_gen:
            return      # сообщения от уже отменённой загрузки
        if kind == "progress":
            self.stop_ticker()
            pct, action, detail, stage, title = data
            if title:
                self.cur_title = title
            self.set_current(pct, detail, busy=True, throttle=True, stage=stage, action=action)
        elif kind == "pp_start":
            self.start_ticker(*data)
        elif kind == "pp_end":
            self.stop_ticker()
        elif kind == "log":
            self.log(data)
        elif kind == "retry":
            n, total = data
            self.set_current(self.current.get("pct") or 0, f"Сервер YouTube не отвечает — пробую ещё раз ({n} из {total})",
                             busy=True, indeterminate=not self.current.get("pct"), stage="dl",
                             action="Жду ответа от YouTube")
        elif kind == "error":
            text, raw = data if isinstance(data, tuple) else (data, data)
            job = getattr(self, "cur_job", None)
            if job:
                job.last_error, job.last_error_raw = text, raw
            write_error_log(job, raw)
            self.push("log", "✗ " + text)

    def log(self, text):
        job = getattr(self, "cur_job", None)
        if text.startswith("✗") and job:
            msg = text.lstrip("✗ ").strip()
            job.last_error = (msg[:140] + "…") if len(msg) > 140 else msg
        self.push("log", text)

    def set_current(self, pct, text, busy=True, indeterminate=False, throttle=False, stage=None, action=None):
        now = time.monotonic()
        if throttle and now - self.last_push < 0.12 and pct < 100:
            return
        self.last_push = now
        with self.lock:
            waiting = len(self.pending)
        done = sum(1 for i in self.items if i["status"] not in ("waiting", "active"))
        total = done + waiting + (1 if self.queue_running else 0)
        job = getattr(self, "cur_job", None) if self.queue_running else None
        self.current = {"pct": round(pct, 1), "text": text, "busy": busy, "indeterminate": indeterminate,
                        "index": done + 1, "total": total, "stage": stage, "action": action,
                        "title": getattr(self, "cur_title", "") if job else "",
                        "mode": job.mode if job else None}
        self.push("current", self.current)

    def start_ticker(self, msg, watch, expected):
        self.ticker_gen += 1
        gen = self.ticker_gen
        t0 = time.monotonic()

        def run():
            while self.ticker_gen == gen and not self.cancel.is_set():
                elapsed = time.monotonic() - t0
                if watch and expected:
                    try:
                        size = os.path.getsize(watch)
                    except OSError:
                        size = 0
                    pct = min(99.0, size / expected * 100)
                    left = ""
                    if size > 0 and elapsed > 2:
                        left = f"Осталось примерно {engine.fmt_time(elapsed * (expected - size) / size)}"
                    self.set_current(pct, left, stage="conv", action=msg)
                else:
                    self.set_current(0, f"Идёт {engine.fmt_time(elapsed)}", indeterminate=True,
                                     stage="conv", action=msg)
                time.sleep(0.5)
        threading.Thread(target=run, daemon=True).start()

    def stop_ticker(self):
        self.ticker_gen += 1

    # ---------- наушники отключили во время записи ----------
    def ask_rescue(self):
        if not self.rescued:
            return
        device = self.rescued[0]["device"]
        titles = [r["title"] for r in self.rescued]
        self.push("rescue", {"device": device, "count": len(titles), "titles": titles[:5],
                             "waiting": self.rescue_wait})

    def rescue(self, choice):
        """choice: downloads — сохранить в «Загрузки»; wait — дождаться наушников; discard — выбросить."""
        if choice == "wait":
            self.rescue_wait = True
            self.toast(f"Хорошо. Подключите «{self.rescued[0]['device']}» — сохраню туда сама", "ok")
            self.try_rescue_to_device()
            return
        items, self.rescued, self.rescue_wait = self.rescued, [], False
        if choice == "discard":
            for r in items:
                import shutil
                shutil.rmtree(r["box"], ignore_errors=True)
                self.item(r["job"].id, status="cancelled", note="не сохранено")
            self.push("state", self.state())
            return
        self._deliver_rescued(items, os.path.expanduser("~/Downloads"))

    def try_rescue_to_device(self):
        if not (self.rescue_wait and self.rescued):
            return
        folder = self.rescued[0]["job"].folder
        if engine.volume_missing(folder):
            return
        items, self.rescued, self.rescue_wait = self.rescued, [], False
        threading.Thread(target=self._deliver_rescued, args=(items, folder), daemon=True).start()

    def _deliver_rescued(self, items, folder):
        where = self.short_path(folder)
        ok = 0
        for r in items:
            try:
                final = self.engine.deliver_rescued(r, folder)
            except Exception as e:  # noqa: BLE001
                self.item(r["job"].id, status="error", note=f"Не получилось сохранить в «{where}»: {e}")
                continue
            if final:
                ok += 1
                self.item(r["job"].id, status="done", note=f"сохранено в «{where}»", path=final)
                self.add_history(r["job"], [(final, r["title"], r["url"])])
        self.current = {"pct": 100, "text": f"Сохранено в «{where}»: {ok}", "busy": False,
                        "indeterminate": False, "done": True, "ok": ok > 0}
        self.toast(f"Сохранено в «{where}»: {ok}", "ok")
        self.push("state", self.state())

    # ---------- наушники ----------
    def watch_volumes(self):
        last = None
        while True:
            try:
                vols = engine.external_volumes()
            except Exception:  # noqa: BLE001
                vols = []
            key = [(n, p, round(f / 1e8)) for n, p, f in vols] + [self.opt("folder")]
            if key != last:
                if last is None or [k[:2] for k in key[:-1]] != [k[:2] for k in last[:-1]] or key[-1] != last[-1]:
                    self.auto_clean()
                last = key
                self.volumes = vols
                self.push("state", self.state())
                self.try_rescue_to_device()
            time.sleep(3)

    def use_volume(self, path):
        self.set_opt("folder", path)
        self.toast(f"Сохраняю на «{os.path.basename(path)}»", "ok")

    # ---------- история ----------
    def add_history(self, job, saved):
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        for path, title, url in saved:
            self.history.insert(0, {"time": now, "title": title, "path": path, "url": url,
                                    "mode": job.mode, "quality": job.quality})
        del self.history[HISTORY_MAX:]
        save_history(self.history)

    def history_view(self):
        out = []
        for i, h in enumerate(self.history):
            path = h.get("path", "")
            exists = os.path.exists(path)
            where = self.short_path(os.path.dirname(path)) if path else ""
            out.append({"i": i, "time": h.get("time", ""), "title": h.get("title", ""), "mode": h.get("mode"),
                        "where": where, "exists": exists, "folder": os.path.isdir(path)})
        return out

    # ---------- обновления ----------
    def check_app_update(self):
        try:
            info = selfupdate.check(APP_VERSION, ssl_context())
        except Exception:  # noqa: BLE001
            return
        if info:
            self.app_update = {"version": info["version"], "notes": info["notes"][:900],
                               "size": f"{info['size'] // 1_000_000} МБ", "_info": info}
            self.push("state", self.state())

    def auto_check_ytdlp(self):
        """Тихо, раз в 3 дня: если вышел новый модуль YouTube — скачать его заранее.
        Он включится при следующем запуске, папе ничего нажимать не нужно."""
        time.sleep(40)
        while True:
            last = self.settings.get("ytdlp_checked", 0)
            if time.time() - last >= YTDLP_CHECK_EVERY and not self.task:
                try:
                    latest = latest_ytdlp_version()
                    have = zip_version(STAGED_YTDLP) or yt_dlp.version.__version__
                    if latest and latest != have:
                        v = update_yt_dlp()
                        if v != yt_dlp.version.__version__:
                            self.ytdlp_staged = v
                            self.push("state", self.state())
                    self.settings["ytdlp_checked"] = time.time()
                    save_settings(self.settings)
                except Exception:  # noqa: BLE001 — нет сети и т.п.: попробуем позже
                    pass
            time.sleep(6 * 3600)

    def update_ytdlp(self):
        if self.task or self.queue_running:
            return
        self.task = "ytdlp"
        self.set_current(0, "Проверяю модуль YouTube на GitHub…", busy=True, indeterminate=True)
        self.push("state", self.state())

        def job():
            try:
                v = update_yt_dlp()
                if v == yt_dlp.version.__version__:
                    self.toast(f"Модуль YouTube уже свежий ({v}) — ничего делать не нужно", "ok")
                    text = f"Модуль YouTube уже свежий ({v})"
                else:
                    self.ytdlp_staged = v
                    self.toast(f"Модуль YouTube обновлён до {v}. Закрой и снова открой программу", "ok")
                    text = f"Модуль YouTube обновлён до {v} — закрой и снова открой программу"
                self.settings["ytdlp_checked"] = time.time()
                save_settings(self.settings)
            except Exception as e:  # noqa: BLE001
                self.toast(f"Не удалось проверить модуль YouTube: {e}", "error")
                text = "Не удалось проверить модуль YouTube"
            self.task = None
            self.current = {"pct": 0, "text": text, "busy": False, "indeterminate": False}
            self.push("state", self.state())
        threading.Thread(target=job, daemon=True).start()

    def update_app(self):
        upd = self.app_update
        if not upd or self.task or self.queue_running:
            return
        info = upd["_info"]
        self.task = "app"
        self.cancel.clear()
        self.push("state", self.state())

        def progress(done, total):
            pct = done / total * 100 if total else 0
            self.set_current(pct, f"Скачиваю версию {info['version']}…", throttle=True)

        def job():
            try:
                work = os.path.join(SUPPORT_DIR, "update")
                dmg = selfupdate.download(info, ssl_context(), work, progress, self.cancel.is_set)
                self.set_current(100, "Устанавливаю новую версию…", indeterminate=True)
                selfupdate.install(dmg, selfupdate.current_app_path(), os.getpid(),
                                   os.path.join(work, "update.log"))
                self.set_current(100, f"Версия {info['version']} установлена. Перезапускаю…")
                time.sleep(1)
                self.window.destroy()
            except Exception as e:  # noqa: BLE001
                self.task = None
                self.current = {"pct": 0, "text": f"Не удалось обновить программу: {e}", "busy": False,
                                "indeterminate": False}
                self.toast(f"Не удалось обновить программу: {e}", "error")
                self.push("state", self.state())
        threading.Thread(target=job, daemon=True).start()


def shutil_disk(path):
    import shutil
    return shutil.disk_usage(path)


class Api:
    """То, что может вызывать страница (window.pywebview.api.*)."""

    def __init__(self, c):
        self._c = c

    def state(self):
        s = self._c.state()
        if s["appUpdate"]:
            s["appUpdate"] = {k: v for k, v in s["appUpdate"].items() if not k.startswith("_")}
        return s

    def set_opt(self, key, value):
        self._c.set_opt(key, value)

    def submit(self, text, cut_from="", cut_to="", to_downloads=False):
        return self._c.submit(text, cut_from, cut_to, bool(to_downloads))

    def add(self, urls, labels, cut_from="", cut_to="", to_downloads=False):
        return self._c.add(urls, labels, cut_from, cut_to, bool(to_downloads))

    def search(self, query):
        try:
            return {"results": self._c.engine.search(query)}
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

    def stop(self):
        self._c.stop()

    def clear_finished(self):
        self._c.clear_finished()

    def paste(self):
        if os.environ.get("YTZ_KEYLOG"):
            print("paste called", flush=True)
        return subprocess.run(["pbpaste"], capture_output=True, text=True).stdout.strip()

    def copy(self, text):
        subprocess.run(["pbcopy"], input=text or "", text=True)

    def choose_folder(self):
        c = self._c
        res = c.window.create_file_dialog(webview.FileDialog.FOLDER, directory=c.opt("folder"))
        if res:
            c.set_opt("folder", res[0] if isinstance(res, (list, tuple)) else res)

    def use_volume(self, path):
        self._c.use_volume(path)

    def open_folder(self):
        folder = self._c.opt("folder")
        problem = self._c.folder_problem(folder)
        if problem:
            return {"error": problem}
        os.makedirs(folder, exist_ok=True)
        subprocess.run(["open", folder])
        return {"ok": True}

    def history(self):
        return self._c.history_view()

    def reveal(self, i):
        h = self._c.history[i] if 0 <= i < len(self._c.history) else None
        if not h or not os.path.exists(h.get("path", "")):
            return {"error": "Файла уже нет на месте (удалён, переименован или наушники не подключены). "
                             "Можно нажать «Скачать снова»"}
        subprocess.run(["open", "-R", h["path"]])
        return {"ok": True}

    def reveal_path(self, path):
        if path and os.path.exists(path):
            subprocess.run(["open", "-R", path])

    def again(self, indexes, to_downloads=False):
        hs = [self._c.history[i] for i in indexes if 0 <= i < len(self._c.history)]
        urls = [h["url"] for h in hs if h.get("url")]
        if not urls:
            return {"error": "Нет ссылки для повторной загрузки"}
        return self._c.add(urls, [h.get("title", "") for h in hs if h.get("url")], "", "", bool(to_downloads))

    def clear_history(self):
        self._c.history.clear()
        save_history(self._c.history)
        self._c.push("state", self._c.state())

    def trash_leftovers(self):
        c = self._c
        found = engine.scan_leftovers(c.opt("folder"))
        n = engine.move_to_trash([p for p, _ in found]) if found else 0
        c.push("state", c.state())
        return {"moved": n}

    def update_ytdlp(self):
        self._c.update_ytdlp()

    def update_app(self):
        self._c.update_app()


RU_MENU = {
    "global.quitConfirmation": "Закрыть программу?", "global.ok": "OK", "global.quit": "Выйти",
    "global.cancel": "Отмена", "global.saveFile": "Сохранить файл",
    "cocoa.menu.about": "О программе", "cocoa.menu.services": "Службы", "cocoa.menu.view": "Вид",
    "cocoa.menu.edit": "Правка", "cocoa.menu.hide": "Скрыть", "cocoa.menu.hideOthers": "Скрыть остальные",
    "cocoa.menu.showAll": "Показать все", "cocoa.menu.quit": "Завершить", "cocoa.menu.fullscreen": "Во весь экран",
    "cocoa.menu.cut": "Вырезать", "cocoa.menu.copy": "Скопировать", "cocoa.menu.paste": "Вставить",
    "cocoa.menu.selectAll": "Выбрать все",
}


def install_cmd_keys(c):
    """⌘V/⌘C/⌘X/⌘A ловим по коду клавиши, а не по букве — поэтому они работают и на русской раскладке.
    Вставку делает сама страница (window.cmdKey)."""
    import AppKit
    from PyObjCTools import AppHelper
    keys = {9: "v", 8: "c", 7: "x", 0: "a"}
    cmd = AppKit.NSEventModifierFlagCommand
    other = AppKit.NSEventModifierFlagControl | AppKit.NSEventModifierFlagOption | AppKit.NSEventModifierFlagShift

    def handler(event):
        flags = event.modifierFlags()
        if os.environ.get("YTZ_KEYLOG"):
            print("key", event.keyCode(), hex(flags), flush=True)
        k = keys.get(event.keyCode())
        if k and flags & cmd and not flags & other:
            threading.Thread(target=lambda: c.window.run_js(f"window.cmdKey && window.cmdKey('{k}')"),
                             daemon=True).start()
            return None
        return event

    def install():
        c._key_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskKeyDown, handler)
    AppHelper.callAfter(install)


DRAG_STRIP = 52   # верхняя строка окна (там нет кнопок — только заголовок)   # верхняя полоса окна (в точках), за которую окно можно таскать


def style_window(c):
    """Окно как у приложений Apple: без серой полосы заголовка, кнопки окна лежат прямо на левой панели.
    Таскать окно — за верхний край, двойной щелчок там — развернуть."""
    import AppKit
    from PyObjCTools import AppHelper
    if not c.window.events.shown.wait(15):
        return
    c.window.events.loaded.wait(15)   # веб-страница становится содержимым окна только после загрузки

    def apply():
        w = c.window.native
        if w is None:
            return
        w.setStyleMask_(w.styleMask() | AppKit.NSWindowStyleMaskFullSizeContentView)
        w.setTitlebarAppearsTransparent_(True)
        w.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        if hasattr(w, "setTitlebarSeparatorStyle_"):
            w.setTitlebarSeparatorStyle_(0)   # NSTitlebarSeparatorStyleNone
        # pywebview красит полосу заголовка в серый цвет окна — из-за этого кнопки окна
        # висели над приложением на отдельной серой полосе. Делаем её прозрачной.
        try:
            frame_view = w.contentView().superview()
            for v in frame_view.subviews():
                if "Titlebar" in v.className() and v.respondsToSelector_("setBackgroundColor:"):
                    v.setBackgroundColor_(AppKit.NSColor.clearColor())
        except Exception:
            pass
        # Новые macOS рисуют над веб-страницей под заголовком матовую «полосу прокрутки» — убираем.
        web = w.contentView()
        try:
            if web.respondsToSelector_("_setAutomaticallyAdjustsContentInsets:"):
                web._setAutomaticallyAdjustsContentInsets_(False)
            if web.respondsToSelector_("setObscuredContentInsets:"):
                web.setObscuredContentInsets_(AppKit.NSEdgeInsetsMake(0, 0, 0, 0))
        except Exception:
            pass
        if os.environ.get("YTZ_DEBUG_WIN"):
            with open(os.path.join(SUPPORT_DIR, "win.log"), "w") as f:
                f.write(f"mask={w.styleMask():#x} transparent={w.titlebarAppearsTransparent()}\n")
                f.write(f"content={web.className()} frame={web.frame()}\n")
                def dump(v, d=0):
                    extra = ""
                    for sel in ("backgroundColor", "isOpaque", "material", "isHidden", "alphaValue"):
                        if v.respondsToSelector_(sel):
                            extra += f" {sel}={getattr(v, sel)()}"
                    f.write("  " * d + f"{v.className()} h={v.frame().size.height:.0f}{extra}\n")
                    if d < 5 and v is not web:
                        for ch in v.subviews():
                            dump(ch, d + 1)
                dump(w.contentView().superview())
                for sel in ("obscuredContentInsets", "_automaticallyAdjustsContentInsets",
                            "_topContentInset", "_obscuredInsets"):
                    if web.respondsToSelector_(sel):
                        f.write(f"{sel} = {getattr(web, sel)()}\n")
        buttons = [w.standardWindowButton_(b) for b in (AppKit.NSWindowCloseButton,
                   AppKit.NSWindowMiniaturizeButton, AppKit.NSWindowZoomButton)]

        def on_mouse_down(event):
            if event.window() is not w:
                return event
            pt = event.locationInWindow()
            height = w.contentView().frame().size.height
            if height - pt.y > DRAG_STRIP:
                return event
            for b in buttons:   # кнопки окна должны нажиматься как обычно
                if b is not None:
                    f = b.convertRect_toView_(b.bounds(), None)
                    if f.origin.x - 4 <= pt.x <= f.origin.x + f.size.width + 4:
                        return event
            if event.clickCount() == 2:
                w.performZoom_(None)
            else:
                w.performWindowDragWithEvent_(event)
            return None

        c._drag_monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskLeftMouseDown, on_mouse_down)
    AppHelper.callAfter(apply)


def run_window():
    # раньше программа называлась «YouTube Загрузчик.app» — переименовываемся и открываемся заново
    try:
        os.makedirs(SUPPORT_DIR, exist_ok=True)
        if selfupdate.migrate_name(selfupdate.current_app_path(), os.getpid(),
                                   os.path.join(SUPPORT_DIR, "rename.log")):
            sys.exit(0)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 — не получилось: просто работаем под старым именем
        pass
    c = Controller()
    with open(os.path.join(ui_dir(), "index.html"), encoding="utf-8") as f:
        html = f.read()
    width, height = 1240, 920   # столько нужно, чтобы во время загрузок всё помещалось без прокрутки
    try:
        import AppKit
        vis = AppKit.NSScreen.mainScreen().visibleFrame().size
        width, height = min(width, int(vis.width) - 40), min(height, int(vis.height) - 20)
    except Exception:  # noqa: BLE001
        pass
    c.window = webview.create_window(APP_NAME, html=html, js_api=Api(c), width=width, height=height,
                                     min_size=(1080, 720), background_color="#F7F7F9")

    def on_start():
        install_cmd_keys(c)
        threading.Thread(target=style_window, args=(c,), daemon=True).start()
        engine.cleanup_work(WORK_DIR)
        threading.Thread(target=c.watch_volumes, daemon=True).start()
        if selfupdate.current_app_path():
            threading.Thread(target=c.check_app_update, daemon=True).start()
        threading.Thread(target=c.auto_check_ytdlp, daemon=True).start()

    webview.start(on_start, localization=RU_MENU, debug=os.environ.get("YTZ_DEBUG") == "1")


# ---------------------------------------------------------------- проверки без окна

def selftest(url, out, quality_video="720p"):
    """--selftest <ссылка> <папка>: скачивает MP3 (с выравниванием громкости) и MP4."""
    ev = queue.Queue()
    eng = engine.Engine(FFMPEG_DIR, DENO, WORK_DIR, lambda k, d: ev.put((k, d)), threading.Event())
    ok = True
    for mode, q, loud in (("mp3", engine.QUALITIES_MP3[0], True), ("mp4", quality_video, False)):
        job = engine.Job(url=url, mode=mode, quality=q, folder=out, loud=loud)
        rc, saved, existing, _ = eng.run(job)
        print(f"{mode}: rc={rc} files={[os.path.basename(s[0]) for s in saved]} existing={len(existing)}")
        ok = ok and rc == 0 and bool(saved or existing)
    while not ev.empty():
        k, d = ev.get()
        if k in ("log", "error"):
            print(d)
    print("SELFTEST", "OK" if ok else "FAIL", "yt-dlp", yt_dlp.version.__version__, "from", yt_dlp.__file__)
    return 0 if ok else 1


def cli_update(apply):
    """--check-update: только проверить; --self-update: скачать и установить (без окна)."""
    info = selfupdate.check(APP_VERSION, ssl_context())
    print("current", APP_VERSION, "latest", info["version"] if info else "(нет новее)")
    if not info or not apply:
        return 0
    work = os.path.join(SUPPORT_DIR, "update")
    dmg = selfupdate.download(info, ssl_context(), work)
    print("downloaded + sha256 OK:", os.path.basename(dmg))
    app = selfupdate.current_app_path()
    selfupdate.install(dmg, app, os.getpid(), os.path.join(work, "update.log"))
    print("staged; replace will run after exit:", app)
    return 0


def main():
    if len(sys.argv) >= 4 and sys.argv[1] == "--selftest":
        sys.exit(selftest(*sys.argv[2:5]))
    if len(sys.argv) >= 2 and sys.argv[1] in ("--check-update", "--self-update"):
        sys.exit(cli_update(sys.argv[1] == "--self-update"))
    run_window()


if __name__ == "__main__":
    main()
