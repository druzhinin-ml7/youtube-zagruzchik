#!/usr/bin/env python3
"""YouTube Загрузчик — музыка в MP3 и видео в MP4.

Самодостаточная версия: Python, yt-dlp, ffmpeg и Deno лежат внутри приложения.
"""

import hashlib
import json
import os
import queue
import ssl
import subprocess
import sys
import threading
import time
import urllib.request

APP_NAME = "YouTube Загрузчик"
APP_VERSION = "1.1.1"
SUPPORT_DIR = os.path.expanduser("~/Library/Application Support/YouTube Downloader")
SETTINGS_PATH = os.path.join(SUPPORT_DIR, "settings.json")
WORK_DIR = os.path.expanduser("~/Library/Caches/YouTube Downloader/work")
UPDATED_YTDLP = os.path.join(SUPPORT_DIR, "yt-dlp.zip")
YTDLP_RELEASE = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"


# --- если пользователь обновил yt-dlp из программы, берём свежую версию ---
def _load_yt_dlp():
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
from yt_dlp.utils import DownloadCancelled  # noqa: E402

import tkinter as tk  # noqa: E402
from tkinter import filedialog, messagebox, ttk  # noqa: E402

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

MODES = {
    "Музыка (MP3)": {
        "qualities": ["320 kbps (лучшее)", "192 kbps", "128 kbps (меньше размер)"],
        "folder": os.path.expanduser("~/Music/YouTube MP3"),
    },
    "Видео (MP4)": {
        "qualities": ["1080p", "720p", "480p", "Максимальное (до 4K)"],
        "folder": os.path.expanduser("~/Movies/YouTube"),
    },
}


def build_args(mode, quality, playlist, folder):
    args = [
        "--ignore-config", "--ffmpeg-location", FFMPEG_DIR,
        "--no-js-runtimes", "--js-runtimes", f"deno:{DENO}",
        "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg",
        "--yes-playlist" if playlist else "--no-playlist",
        "--ignore-errors", "--no-overwrites",
        "-P", folder, "-P", f"temp:{WORK_DIR}", "-o", "%(title)s.%(ext)s",
    ]
    if mode.startswith("Музыка"):
        kbps = quality.split()[0]
        args += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", f"{kbps}K"]
    else:
        if quality.startswith("Макс"):
            fmt = "bv*+ba/b"
        else:
            h = quality.rstrip("p")
            # H.264 + AAC открываются везде (QuickTime, iPhone, телевизоры)
            fmt = (f"bv*[vcodec^=avc1][height<={h}]+ba[ext=m4a]/"
                   f"b[ext=mp4][height<={h}]/bv*[height<={h}]+ba/b[height<={h}]/b")
        args += ["-f", fmt, "--merge-output-format", "mp4"]
    return args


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


def update_yt_dlp():
    """Скачивает официальную свежую сборку yt-dlp и проверяет её контрольную сумму."""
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
    os.replace(tmp, UPDATED_YTDLP)
    # версию вытаскиваем из самого архива
    import zipfile
    with zipfile.ZipFile(UPDATED_YTDLP) as z:
        src = z.read("yt_dlp/version.py").decode()
    for line in src.splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("'\"")
    return "?"


class Logger:
    def __init__(self, events):
        self.events = events

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        if "JavaScript runtime" in msg or "Unknown codec" in msg:
            return
        self.events.put(("log", "⚠ " + msg))

    def error(self, msg):
        self.events.put(("log", "✗ " + msg.replace("ERROR: ", "")))


class App:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.worker = None
        self.cancel = threading.Event()
        self.saved = []
        self.settings = load_settings()

        root.title(APP_NAME)
        root.minsize(600, 460)

        frm = ttk.Frame(root, padding=16)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)

        # режим
        self.mode = tk.StringVar(value=self.settings.get("mode", next(iter(MODES))))
        if self.mode.get() not in MODES:
            self.mode.set(next(iter(MODES)))
        mode_row = ttk.Frame(frm)
        mode_row.grid(row=0, column=0, sticky="w", pady=(0, 12))
        for m in MODES:
            ttk.Radiobutton(mode_row, text=m, value=m, variable=self.mode,
                            command=self.on_mode).pack(side="left", padx=(0, 18))

        ttk.Label(frm, text="Ссылка на видео или плейлист:").grid(row=1, column=0, sticky="w")
        url_row = ttk.Frame(frm)
        url_row.grid(row=2, column=0, sticky="ew", pady=(4, 12))
        url_row.columnconfigure(0, weight=1)
        self.url = tk.StringVar()
        entry = ttk.Entry(url_row, textvariable=self.url)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", lambda e: self.start())
        ttk.Button(url_row, text="Вставить", command=self.paste).grid(row=0, column=1, padx=(8, 0))

        opts = ttk.Frame(frm)
        opts.grid(row=3, column=0, sticky="ew")
        ttk.Label(opts, text="Качество:").grid(row=0, column=0, sticky="w")
        self.quality = tk.StringVar()
        self.quality_box = ttk.Combobox(opts, textvariable=self.quality, state="readonly", width=24)
        self.quality_box.grid(row=0, column=1, sticky="w", padx=(8, 16))
        self.playlist = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Весь плейлист", variable=self.playlist).grid(row=0, column=2, sticky="w")

        folder_row = ttk.Frame(frm)
        folder_row.grid(row=4, column=0, sticky="ew", pady=(10, 12))
        folder_row.columnconfigure(1, weight=1)
        ttk.Label(folder_row, text="Папка:").grid(row=0, column=0, sticky="w")
        self.folder = tk.StringVar()
        ttk.Label(folder_row, textvariable=self.folder, foreground="#666").grid(row=0, column=1, sticky="w", padx=8)
        ttk.Button(folder_row, text="Изменить…", command=self.choose_folder).grid(row=0, column=2)

        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, sticky="ew")
        self.go_btn = ttk.Button(btns, text="⬇  Скачать", command=self.start)
        self.go_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="Отмена", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        ttk.Button(btns, text="Открыть папку", command=self.open_folder).pack(side="right")
        self.upd_btn = ttk.Button(btns, text="Обновить загрузчик", command=self.update)
        self.upd_btn.pack(side="right", padx=8)

        self.status = tk.StringVar(value="Вставь ссылку и нажми «Скачать».")
        ttk.Label(frm, textvariable=self.status, wraplength=560).grid(row=6, column=0, sticky="w", pady=(14, 4))
        self.bar = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.bar.grid(row=7, column=0, sticky="ew")

        self.log = tk.Text(frm, height=8, wrap="word", state="disabled",
                           font=("Menlo", 11), relief="flat", background="#f4f4f4")
        self.log.grid(row=8, column=0, sticky="nsew", pady=(12, 0))
        frm.rowconfigure(8, weight=1)

        bottom = ttk.Frame(frm)
        bottom.grid(row=9, column=0, sticky="ew", pady=(6, 0))
        self.app_upd_btn = ttk.Button(bottom, command=self.update_app)  # покажется, если есть новая версия
        self.app_update = None
        ttk.Label(bottom, text=f"Версия {APP_VERSION} · yt-dlp {yt_dlp.version.__version__}",
                  foreground="#999").pack(side="right")

        self.on_mode()
        # ⌘V/⌘C/⌘X/⌘A на русской раскладке: Tk видит там «м», «с», «ч», «ф»
        root.bind_all("<Command-Key>", self.cmd_key, add="+")
        entry.focus_set()
        if selfupdate.current_app_path():
            threading.Thread(target=self.check_app_update, daemon=True).start()
        root.after(100, self.poll)

    # ---------- настройки ----------
    def on_mode(self):
        m = self.mode.get()
        qs = MODES[m]["qualities"]
        self.quality_box["values"] = qs
        saved_q = self.settings.get(f"quality:{m}")
        self.quality.set(saved_q if saved_q in qs else qs[0])
        self.folder.set(self.settings.get(f"folder:{m}", MODES[m]["folder"]))

    def remember(self):
        m = self.mode.get()
        self.settings["mode"] = m
        self.settings[f"quality:{m}"] = self.quality.get()
        self.settings[f"folder:{m}"] = self.folder.get()
        save_settings(self.settings)

    CMD_KEYS = {
        "cyrillic_em": "<<Paste>>", "cyrillic_es": "<<Copy>>",
        "cyrillic_che": "<<Cut>>", "cyrillic_ef": "select_all",
    }

    def cmd_key(self, event):
        action = self.CMD_KEYS.get(event.keysym.lower())
        if event.keysym.lower() == "a":
            action = "select_all"  # в Tk ⌘A по умолчанию не выделяет текст
        w = event.widget
        if not action or not isinstance(w, (tk.Entry, ttk.Entry, tk.Text)):
            return None
        if action == "select_all":
            if isinstance(w, tk.Text):
                w.tag_add("sel", "1.0", "end")
            else:
                w.select_range(0, "end")
                w.icursor("end")
        else:
            w.event_generate(action)
        return "break"

    def paste(self):
        try:
            self.url.set(self.root.clipboard_get().strip())
        except tk.TclError:
            pass

    def choose_folder(self):
        path = filedialog.askdirectory(initialdir=self.folder.get())
        if path:
            self.folder.set(path)
            self.remember()

    def open_folder(self):
        os.makedirs(self.folder.get(), exist_ok=True)
        subprocess.run(["open", self.folder.get()])

    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def busy(self, on):
        self.go_btn.configure(state="disabled" if on else "normal")
        self.upd_btn.configure(state="disabled" if on else "normal")
        self.app_upd_btn.configure(state="disabled" if on else "normal")
        self.stop_btn.configure(state="normal" if on else "disabled")

    # ---------- скачивание ----------
    def start(self):
        if self.worker:
            return
        url = self.url.get().strip()
        if not url.startswith(("http://", "https://")):
            messagebox.showwarning(APP_NAME, "Вставь ссылку, которая начинается с https://")
            return
        folder = self.folder.get()
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Не могу создать папку:\n{e}")
            return
        self.remember()

        args = build_args(self.mode.get(), self.quality.get(), self.playlist.get(), folder)
        opts = yt_dlp.parse_options(args).ydl_opts
        opts.update({
            "logger": Logger(self.events),
            "progress_hooks": [self.on_progress],
            "postprocessor_hooks": [self.on_pp],
            "noprogress": True,
        })

        self.saved = []
        self.existing = []
        self.kbps = int(self.quality.get().split()[0]) if self.mode.get().startswith("Музыка") else 0
        self.target_folder = folder
        self.target_ext = "mp3" if self.mode.get().startswith("Музыка") else "mp4"
        self.cancel.clear()
        self.stop_spinner()
        self.bar["value"] = 0
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.status.set("Получаю информацию о видео…")
        self.busy(True)
        self.worker = threading.Thread(target=self.run, args=(opts, url), daemon=True)
        self.worker.start()

    def run(self, opts, url):
        code = 0
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.add_post_hook(lambda path: self.events.put(("saved", path)))
                ydl.params["match_filter"] = self.skip_existing(ydl, self.target_ext)
                code = ydl.download([url])
        except DownloadCancelled:
            code = -1
        except Exception as e:  # noqa: BLE001
            self.events.put(("log", f"✗ {e}"))
            code = 1
        self.events.put(("done", code))

    def skip_existing(self, ydl, ext):
        """Не скачиваем заново, если такой файл уже лежит в папке."""
        def check(info, *, incomplete=False):
            if incomplete:
                return None
            try:
                path = os.path.splitext(ydl.prepare_filename(info))[0] + "." + ext
            except Exception:  # noqa: BLE001
                return None
            if os.path.exists(path):
                self.events.put(("exists", path))
                return "файл уже есть в папке"
            return None
        return check

    def on_progress(self, d):
        if self.cancel.is_set():
            raise DownloadCancelled()
        if d.get("status") != "downloading":
            return
        info = d.get("info_dict") or {}
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        pct = d.get("downloaded_bytes", 0) / total * 100 if total else 0
        idx, n = info.get("playlist_index"), info.get("n_entries")
        prefix = f"[{idx}/{n}] " if idx and n else ""
        part = ""
        if info.get("requested_formats"):
            part = " (звук)" if info.get("vcodec") == "none" else " (видео)"
        self.events.put(("progress", (pct, f"{prefix}Скачиваю{part}: {info.get('title', '')} — {pct:.0f}%")))

    def on_pp(self, d):
        """Этапы после скачивания. Для конвертации и копирования считаем проценты
        по размеру файла, который сейчас пишется."""
        names = {
            "ExtractAudio": "Конвертирую в MP3",
            "Merger": "Соединяю видео и звук",
            "EmbedThumbnail": "Добавляю обложку",
            "MoveFilesAfterDownload": "Сохраняю в папку",
        }
        pp = d.get("postprocessor")
        msg = names.get(pp)
        if not msg:
            return
        if d.get("status") == "finished":
            self.events.put(("pp_end", None))
            return
        if d.get("status") != "started":
            return
        info = d.get("info_dict") or {}
        src = info.get("filepath") or ""
        watch, expected = None, 0
        try:
            if pp == "ExtractAudio" and src and info.get("duration") and self.kbps:
                # MP3 с постоянным битрейтом: размер = длительность × битрейт
                watch = os.path.splitext(src)[0] + ".mp3"
                expected = info["duration"] * self.kbps * 1000 / 8
            elif pp == "MoveFilesAfterDownload" and src and os.path.exists(src):
                dest = os.path.join(self.target_folder, os.path.basename(src))
                if os.stat(src).st_dev != os.stat(self.target_folder).st_dev:  # другой диск — будет копирование
                    watch, expected = dest, os.path.getsize(src)
        except OSError:
            watch = None
        if pp == "MoveFilesAfterDownload" and not watch:
            return  # тот же диск: перемещение мгновенное
        self.events.put(("pp_start", (msg, watch, expected)))

    # ---------- «крутилка» и секундомер, пока идёт конвертация ----------
    def start_spinner(self, data):
        self.pp_msg, self.pp_watch, self.pp_expected = data
        self.pp_t0 = time.monotonic()
        self.bar.stop()
        if self.pp_watch:
            self.bar.configure(mode="determinate")
            self.bar["value"] = 0
        else:
            self.bar.configure(mode="indeterminate")
            self.bar.start(12)
        self.tick()

    def stop_spinner(self):
        self.pp_t0 = None
        self.bar.stop()
        self.bar.configure(mode="determinate")

    @staticmethod
    def mmss(sec):
        sec = max(0, int(sec))
        return f"{sec // 60}:{sec % 60:02d}"

    def tick(self):
        if not getattr(self, "pp_t0", None):
            return
        elapsed = time.monotonic() - self.pp_t0
        size = 0
        if self.pp_watch:
            try:
                size = os.path.getsize(self.pp_watch)
            except OSError:
                pass
        if self.pp_watch and self.pp_expected:
            pct = min(99.0, size / self.pp_expected * 100)
            self.bar["value"] = pct
            left = ""
            if size > 0 and elapsed > 2:
                left = f" · осталось ~{self.mmss(elapsed * (self.pp_expected - size) / size)}"
            self.status.set(f"{self.pp_msg}… {pct:.0f}%{left}")
        else:
            self.status.set(f"{self.pp_msg}…  {self.mmss(elapsed)}")
        self.root.after(500, self.tick)

    def stop(self):
        if self.worker:
            self.cancel.set()
            self.status.set("Останавливаю…")

    # ---------- обновление yt-dlp ----------
    def update(self):
        if self.worker:
            return
        self.busy(True)
        self.stop_btn.configure(state="disabled")
        self.status.set("Скачиваю свежую версию загрузчика с GitHub…")

        def job():
            try:
                v = update_yt_dlp()
                self.events.put(("updated", v))
            except Exception as e:  # noqa: BLE001
                self.events.put(("update_failed", str(e)))
            self.events.put(("idle", None))

        self.worker = threading.Thread(target=job, daemon=True)
        self.worker.start()

    # ---------- обновление самой программы (GitHub) ----------
    def check_app_update(self):
        try:
            info = selfupdate.check(APP_VERSION, ssl_context())
        except Exception:  # noqa: BLE001 — нет сети или GitHub недоступен: молча пропускаем
            return
        if info:
            self.events.put(("app_update", info))

    def update_app(self):
        info = self.app_update
        if not info or self.worker:
            return
        notes = f"\n\nЧто нового:\n{info['notes'][:600]}" if info["notes"] else ""
        if not messagebox.askyesno(APP_NAME, f"Обновить программу до версии {info['version']}?\n"
                                   f"Размер: {info['size'] // 1_000_000} МБ. После обновления "
                                   f"программа перезапустится.{notes}"):
            return
        self.busy(True)
        self.stop_btn.configure(state="normal")
        self.cancel.clear()
        self.bar["value"] = 0
        self.status.set("Скачиваю новую версию программы…")

        def progress(done, total):
            pct = done / total * 100 if total else 0
            self.events.put(("progress", (pct, f"Скачиваю версию {info['version']}… {pct:.0f}%")))

        def job():
            try:
                work = os.path.join(SUPPORT_DIR, "update")
                dmg = selfupdate.download(info, ssl_context(), work, progress, self.cancel.is_set)
                self.events.put(("status", "Устанавливаю новую версию…"))
                selfupdate.install(dmg, selfupdate.current_app_path(), os.getpid(),
                                   os.path.join(work, "update.log"))
                self.events.put(("app_update_ready", info["version"]))
            except Exception as e:  # noqa: BLE001
                self.events.put(("app_update_failed", str(e)))
                self.events.put(("idle", None))

        self.worker = threading.Thread(target=job, daemon=True)
        self.worker.start()

    # ---------- события из фонового потока ----------
    def poll(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "progress":
                    self.stop_spinner()
                    self.bar["value"], text = data
                    self.status.set(text)
                elif kind == "status":
                    self.status.set(data)
                elif kind == "log":
                    self.write_log(data)
                elif kind == "pp_start":
                    self.start_spinner(data)
                elif kind == "pp_end":
                    self.stop_spinner()
                    self.bar["value"] = 100
                elif kind == "exists":
                    self.existing.append(data)
                    self.write_log("• уже есть в папке, не скачивал: " + os.path.basename(data))
                elif kind == "saved":
                    self.saved.append(data)
                    self.write_log("✓ " + os.path.basename(data))
                elif kind == "done":
                    self.finish(data)
                elif kind == "updated":
                    self.status.set(f"Загрузчик обновлён до {data}. Перезапусти программу.")
                    messagebox.showinfo(APP_NAME, f"Готово: yt-dlp {data}.\nЗакрой и снова открой программу.")
                elif kind == "update_failed":
                    self.status.set(f"Не удалось обновить: {data}")
                elif kind == "app_update":
                    self.app_update = data
                    self.app_upd_btn.configure(text=f"⬆  Обновить программу до {data['version']}")
                    self.app_upd_btn.pack(side="left")
                elif kind == "app_update_ready":
                    self.status.set(f"Версия {data} установлена. Перезапускаю…")
                    self.root.after(800, self.root.destroy)
                elif kind == "app_update_failed":
                    self.bar["value"] = 0
                    self.status.set(f"Не удалось обновить программу: {data}")
                    messagebox.showerror(APP_NAME, f"Не удалось обновить программу:\n{data}")
                elif kind == "idle":
                    self.worker = None
                    self.busy(False)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def finish(self, code):
        self.worker = None
        self.busy(False)
        self.stop_spinner()
        n, e = len(self.saved), len(self.existing)
        if code == -1:
            self.status.set("Отменено.")
        elif n:
            self.bar["value"] = 100
            extra = f" Уже были в папке: {e}." if e else ""
            self.status.set(f"Готово! Скачано файлов: {n}.{extra}")
            self.url.set("")
        elif e:
            self.bar["value"] = 100
            self.status.set("Этот файл уже есть в папке — заново не скачивал. "
                            "Удали или переименуй старый, если нужен новый.")
        elif code == 0:
            self.status.set("Нечего скачивать.")
        else:
            self.status.set("Не получилось скачать (подробности ниже). Если ошибка повторяется — "
                            "нажми «Обновить загрузчик».")


def selftest(url, out, quality_video="720p"):
    """Проверка без окна: --selftest <ссылка> <папка>. Скачивает MP3 и MP4."""
    ev = queue.Queue()
    ok = True
    for mode, q in (("Музыка (MP3)", "320 kbps (лучшее)"), ("Видео (MP4)", quality_video)):
        opts = yt_dlp.parse_options(build_args(mode, q, False, out)).ydl_opts
        opts.update({"logger": Logger(ev), "noprogress": True})
        saved = []
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.add_post_hook(saved.append)
            rc = ydl.download([url])
        print(f"{mode}: rc={rc} files={[os.path.basename(s) for s in saved]}")
        ok = ok and rc == 0 and bool(saved)
    while not ev.empty():
        print(ev.get()[1])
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
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
