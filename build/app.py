#!/usr/bin/env python3
"""YouTube Загрузчик — музыка в MP3 и видео в MP4.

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

APP_NAME = "YouTube Загрузчик"
APP_VERSION = "1.2.0"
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

import tkinter as tk  # noqa: E402
from tkinter import filedialog, messagebox, ttk  # noqa: E402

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
    "Музыка (MP3)": {"ext": "mp3", "qualities": engine.QUALITIES_MP3,
                     "folder": os.path.expanduser("~/Music/YouTube MP3")},
    "Видео (MP4)": {"ext": "mp4", "qualities": engine.QUALITIES_MP4,
                    "folder": os.path.expanduser("~/Movies/YouTube")},
}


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


# ---------------------------------------------------------------- окно

class App:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.pending = collections.deque()      # очередь заданий
        self.queue_running = False              # идёт ли обработка очереди
        self.task = None                        # обновление yt-dlp / программы
        self.batch_total = self.batch_done = 0
        self.batch_saved, self.batch_existing, self.batch_failed = [], [], 0
        self.cur_prefix = ""
        self.volumes = []
        self.settings = load_settings()
        self.history = load_history()
        self.engine = engine.Engine(FFMPEG_DIR, DENO, WORK_DIR, self.emit, self.cancel)

        root.title(APP_NAME)
        root.minsize(660, 640)

        frm = ttk.Frame(root, padding=(16, 12, 16, 10))
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        r = 0

        # режим + история
        top = ttk.Frame(frm)
        top.grid(row=r, column=0, sticky="ew", pady=(0, 10)); r += 1
        self.mode = tk.StringVar(value=self.settings.get("mode", next(iter(MODES))))
        if self.mode.get() not in MODES:
            self.mode.set(next(iter(MODES)))
        for m in MODES:
            ttk.Radiobutton(top, text=m, value=m, variable=self.mode,
                            command=self.on_mode).pack(side="left", padx=(0, 18))
        ttk.Button(top, text="История", command=self.show_history).pack(side="right")

        # ссылки / поиск
        ttk.Label(frm, text="Ссылки (можно несколько — каждая с новой строки) или название песни для поиска:"
                  ).grid(row=r, column=0, sticky="w"); r += 1
        links = ttk.Frame(frm)
        links.grid(row=r, column=0, sticky="ew", pady=(4, 10)); r += 1
        links.columnconfigure(0, weight=1)
        self.links = tk.Text(links, height=3, wrap="char", font=("Helvetica", 13), undo=True,
                             relief="solid", borderwidth=1, highlightthickness=0)
        self.links.grid(row=0, column=0, rowspan=2, sticky="ew")
        self.links.bind("<Return>", self.on_return)
        self.links.bind("<KP_Enter>", self.on_return)
        ttk.Button(links, text="Вставить", command=self.paste).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        ttk.Button(links, text="Найти…", command=self.search_from_box).grid(row=1, column=1, sticky="ew",
                                                                           padx=(8, 0), pady=(4, 0))

        # качество / плейлист
        opts = ttk.Frame(frm)
        opts.grid(row=r, column=0, sticky="ew"); r += 1
        ttk.Label(opts, text="Качество:").pack(side="left")
        self.quality = tk.StringVar()
        self.quality_box = ttk.Combobox(opts, textvariable=self.quality, state="readonly", width=22)
        self.quality_box.pack(side="left", padx=(8, 16))
        self.playlist = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Весь плейлист (с номерами 01, 02…)", variable=self.playlist).pack(side="left")

        # дополнительные настройки
        extra = ttk.Frame(frm)
        extra.grid(row=r, column=0, sticky="ew", pady=(8, 0)); r += 1
        self.split = tk.BooleanVar(value=self.settings.get("split", False))
        self.loud = tk.BooleanVar(value=self.settings.get("loud", False))
        self.clean = tk.BooleanVar(value=self.settings.get("clean", True))
        self.split_cb = ttk.Checkbutton(extra, text="Делить микс на треки по главам", variable=self.split,
                                        command=self.remember)
        self.split_cb.grid(row=0, column=0, sticky="w", padx=(0, 16))
        self.loud_cb = ttk.Checkbutton(extra, text="Одинаковая громкость", variable=self.loud,
                                       command=self.remember)
        self.loud_cb.grid(row=0, column=1, sticky="w", padx=(0, 16))
        ttk.Checkbutton(extra, text="Чистые названия (без #хэштегов и эмодзи)", variable=self.clean,
                        command=self.remember).grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))

        cut = ttk.Frame(frm)
        cut.grid(row=r, column=0, sticky="ew", pady=(8, 0)); r += 1
        ttk.Label(cut, text="Только отрезок:  с").pack(side="left")
        self.cut_from = tk.StringVar()
        self.cut_to = tk.StringVar()
        ttk.Entry(cut, textvariable=self.cut_from, width=8).pack(side="left", padx=6)
        ttk.Label(cut, text="до").pack(side="left")
        ttk.Entry(cut, textvariable=self.cut_to, width=8).pack(side="left", padx=6)
        ttk.Label(cut, text="например 1:30 и 4:05 · пусто = целиком", foreground="#888").pack(side="left", padx=6)

        # папка
        folder_row = ttk.Frame(frm)
        folder_row.grid(row=r, column=0, sticky="ew", pady=(10, 0)); r += 1
        folder_row.columnconfigure(1, weight=1)
        ttk.Label(folder_row, text="Папка:").grid(row=0, column=0, sticky="w")
        self.folder = tk.StringVar()
        ttk.Label(folder_row, textvariable=self.folder, foreground="#666").grid(row=0, column=1, sticky="w", padx=8)
        ttk.Button(folder_row, text="Изменить…", command=self.choose_folder).grid(row=0, column=2)

        # наушники / флешки
        self.vol_frame = ttk.Frame(frm)
        self.vol_frame.grid(row=r, column=0, sticky="ew", pady=(6, 0)); r += 1

        # кнопки
        btns = ttk.Frame(frm)
        btns.grid(row=r, column=0, sticky="ew", pady=(12, 0)); r += 1
        self.go_btn = ttk.Button(btns, text="⬇  Скачать", command=self.start)
        self.go_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="Отмена", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        self.queue_lbl = ttk.Label(btns, text="", foreground="#666")
        self.queue_lbl.pack(side="left", padx=4)
        ttk.Button(btns, text="Открыть папку", command=self.open_folder).pack(side="right")
        self.upd_btn = ttk.Button(btns, text="Обновить загрузчик", command=self.update)
        self.upd_btn.pack(side="right", padx=8)

        self.status = tk.StringVar(value="Вставь ссылку (или напиши название) и нажми «Скачать».")
        ttk.Label(frm, textvariable=self.status, wraplength=620).grid(row=r, column=0, sticky="w", pady=(12, 4))
        r += 1
        self.bar = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.bar.grid(row=r, column=0, sticky="ew"); r += 1

        self.log = tk.Text(frm, height=7, wrap="word", state="disabled",
                           font=("Menlo", 11), relief="flat", background="#f4f4f4")
        self.log.grid(row=r, column=0, sticky="nsew", pady=(10, 0))
        frm.rowconfigure(r, weight=1); r += 1

        bottom = ttk.Frame(frm)
        bottom.grid(row=r, column=0, sticky="ew", pady=(6, 0))
        self.app_upd_btn = ttk.Button(bottom, command=self.update_app)  # покажется, если есть новая версия
        self.app_update = None
        ttk.Label(bottom, text=f"Версия {APP_VERSION} · yt-dlp {yt_dlp.version.__version__}",
                  foreground="#999").pack(side="right")

        self.on_mode()
        # ⌘V/⌘C/⌘X/⌘A на русской раскладке: Tk видит там «м», «с», «ч», «ф»
        root.bind_all("<Command-Key>", self.cmd_key, add="+")
        self.links.focus_set()
        if selfupdate.current_app_path():
            threading.Thread(target=self.check_app_update, daemon=True).start()
        threading.Thread(target=self.watch_volumes, daemon=True).start()
        root.after(100, self.poll)

    # ---------- общие мелочи ----------
    def emit(self, kind, data):
        self.events.put((kind, data))

    def on_mode(self):
        m = self.mode.get()
        qs = MODES[m]["qualities"]
        self.quality_box["values"] = qs
        saved_q = self.settings.get(f"quality:{m}")
        self.quality.set(saved_q if saved_q in qs else qs[0])
        self.folder.set(self.settings.get(f"folder:{m}", MODES[m]["folder"]))
        mp3 = MODES[m]["ext"] == "mp3"
        for cb in (self.split_cb, self.loud_cb):
            cb.configure(state="normal" if mp3 else "disabled")
        self.render_volumes()

    def remember(self):
        m = self.mode.get()
        self.settings.update({"mode": m, f"quality:{m}": self.quality.get(), f"folder:{m}": self.folder.get(),
                              "split": self.split.get(), "loud": self.loud.get(), "clean": self.clean.get()})
        save_settings(self.settings)

    CMD_KEYS = {
        "cyrillic_em": "<<Paste>>", "cyrillic_es": "<<Copy>>",
        "cyrillic_che": "<<Cut>>", "cyrillic_ef": "select_all",
    }

    def cmd_key(self, event):
        key = event.keysym.lower()
        action = self.CMD_KEYS.get(key)
        if key == "a":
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

    def on_return(self, event):
        if event.state & 0x1:  # Shift+Enter — новая строка
            return None
        self.start()
        return "break"

    def links_text(self):
        return self.links.get("1.0", "end").strip()

    def set_links(self, text):
        self.links.delete("1.0", "end")
        if text:
            self.links.insert("1.0", text)

    def paste(self):
        try:
            clip = self.root.clipboard_get().strip()
        except tk.TclError:
            return
        cur = self.links_text()
        self.set_links(f"{cur}\n{clip}" if cur else clip)
        self.links.see("end")

    def choose_folder(self):
        path = filedialog.askdirectory(initialdir=self.folder.get())
        if path:
            self.folder.set(path)
            self.remember()
            self.render_volumes()

    def open_folder(self):
        folder = self.folder.get()
        if self.folder_problem(folder):
            messagebox.showwarning(APP_NAME, self.folder_problem(folder))
            return
        os.makedirs(folder, exist_ok=True)
        subprocess.run(["open", folder])

    @staticmethod
    def folder_problem(folder):
        """Папка на отключённых наушниках/флешке?"""
        parts = os.path.normpath(folder).split(os.sep)
        if len(parts) >= 3 and parts[1] == "Volumes":
            vol = os.sep.join(parts[:3])
            if not os.path.ismount(vol):
                return (f"Диск «{parts[2]}» не подключён. Подключи наушники/флешку "
                        "или выбери другую папку.")
        return None

    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def refresh_buttons(self):
        task = self.task is not None
        self.go_btn.configure(state="disabled" if task else "normal")
        self.go_btn.configure(text="＋  В очередь" if self.queue_running else "⬇  Скачать")
        self.upd_btn.configure(state="disabled" if (task or self.queue_running) else "normal")
        self.app_upd_btn.configure(state="disabled" if (task or self.queue_running) else "normal")
        self.stop_btn.configure(state="normal" if (self.queue_running or task) else "disabled")
        with self.lock:
            waiting = len(self.pending)
        self.queue_lbl.configure(text=f"в очереди ещё: {waiting}" if waiting else "")

    # ---------- наушники / флешки ----------
    def watch_volumes(self):
        last = None
        while True:
            try:
                vols = engine.external_volumes()
            except Exception:  # noqa: BLE001
                vols = []
            key = [(n, p, round(f / 1e8)) for n, p, f in vols]
            if key != last:
                last = key
                self.emit("volumes", vols)
            time.sleep(3)

    def render_volumes(self):
        for w in self.vol_frame.winfo_children():
            w.destroy()
        folder = os.path.normpath(self.folder.get())
        for name, path, free in self.volumes[:3]:
            row = ttk.Frame(self.vol_frame)
            row.pack(fill="x", pady=1)
            ttk.Label(row, text=f"🎧  {name}  ·  свободно {engine.fmt_size(free)}").pack(side="left")
            here = folder == path or folder.startswith(path + os.sep)
            if here:
                ttk.Label(row, text="✓ сохраняю сюда", foreground="#2a7d2a").pack(side="left", padx=10)
            else:
                ttk.Button(row, text="Сохранять сюда",
                           command=lambda p=path: self.use_volume(p)).pack(side="left", padx=10)

    def use_volume(self, path):
        self.folder.set(path)
        self.remember()
        self.render_volumes()
        self.status.set(f"Файлы будут сохраняться на «{os.path.basename(path)}».")

    # ---------- очередь ----------
    def make_job(self, url):
        m = self.mode.get()
        return engine.Job(url=url, mode=MODES[m]["ext"], quality=self.quality.get(), folder=self.folder.get(),
                          playlist=self.playlist.get(), split=self.split.get(), loud=self.loud.get(),
                          clean=self.clean.get(), cut_start=self.cut_values[0], cut_end=self.cut_values[1])

    def read_cut(self):
        try:
            a, b = engine.parse_time(self.cut_from.get()), engine.parse_time(self.cut_to.get())
        except ValueError as e:
            messagebox.showwarning(APP_NAME, f"Не понимаю время «{e}». Пиши так: 1:30 или 1:02:03.")
            return None
        if a is not None and b is not None and b <= a:
            messagebox.showwarning(APP_NAME, "Конец отрезка должен быть позже начала.")
            return None
        return (a if a else None, b)

    def start(self):
        if self.task:
            return
        text = self.links_text()
        if not text:
            messagebox.showwarning(APP_NAME, "Вставь ссылку на видео или напиши название песни.")
            return
        urls = engine.find_urls(text)
        if not urls:
            self.open_search(text)
            return
        self.add_urls(urls)
        self.set_links("")

    def add_urls(self, urls):
        cut = self.read_cut()
        if cut is None:
            return False
        folder = self.folder.get()
        problem = self.folder_problem(folder)
        if problem:
            messagebox.showwarning(APP_NAME, problem)
            return False
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Не могу создать папку:\n{e}")
            return False
        if self.cancel.is_set() and self.queue_running:
            messagebox.showinfo(APP_NAME, "Подожди секунду — останавливаю предыдущие загрузки.")
            return False
        self.remember()
        self.cut_values = cut
        jobs = [self.make_job(u) for u in urls]
        with self.lock:
            self.pending.extend(jobs)
            start_worker = not self.queue_running
            self.queue_running = True
        if start_worker:
            self.cancel.clear()
            self.batch_total, self.batch_done = 0, 0
            self.batch_saved, self.batch_existing, self.batch_failed = [], [], 0
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")
            self.bar["value"] = 0
            self.status.set("Получаю информацию о видео…")
            threading.Thread(target=self.run_queue, daemon=True).start()
        else:
            self.write_log(f"＋ добавлено в очередь: {len(jobs)}")
        self.batch_total += len(jobs)
        self.refresh_buttons()
        return True

    def run_queue(self):
        while True:
            with self.lock:
                if self.cancel.is_set():
                    self.pending.clear()
                if not self.pending:
                    self.queue_running = False
                    break
                job = self.pending.popleft()
            self.emit("job_start", job)
            try:
                code, saved, existing = self.engine.run(job)
            except Exception as e:  # noqa: BLE001
                self.emit("log", f"✗ {e}")
                code, saved, existing = 1, [], []
            self.emit("job_done", (job, code, saved, existing))
        self.emit("all_done", None)

    def stop(self):
        if self.queue_running or self.task:
            self.cancel.set()
            self.status.set("Останавливаю…")

    # ---------- поиск ----------
    def search_from_box(self):
        text = self.links_text()
        if engine.find_urls(text):
            messagebox.showinfo(APP_NAME, "Это ссылка — просто нажми «Скачать». "
                                "Для поиска напиши название песни или исполнителя.")
            return
        self.open_search(text)

    def open_search(self, query):
        win = tk.Toplevel(self.root)
        win.title("Поиск на YouTube")
        win.geometry("820x480")
        win.transient(self.root)
        f = ttk.Frame(win, padding=12)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)
        qv = tk.StringVar(value=query)
        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        top.columnconfigure(0, weight=1)
        qe = ttk.Entry(top, textvariable=qv)
        qe.grid(row=0, column=0, sticky="ew")
        lb = tk.Listbox(f, selectmode="extended", font=("Helvetica", 13), activestyle="none")
        lb.grid(row=1, column=0, sticky="nsew")
        sb = ttk.Scrollbar(f, orient="vertical", command=lb.yview)
        sb.grid(row=1, column=1, sticky="ns")
        lb.configure(yscrollcommand=sb.set)
        info = tk.StringVar(value="")
        ttk.Label(f, textvariable=info, foreground="#666", wraplength=760).grid(row=2, column=0, sticky="w",
                                                                               pady=(6, 0))
        results = []

        def fill(items, err=None):
            if not win.winfo_exists():
                return
            results[:] = items
            lb.delete(0, "end")
            for it in items:
                dur = f"  ({engine.fmt_time(it['duration'])})" if it.get("duration") else ""
                ch = f" — {it['channel']}" if it.get("channel") else ""
                lb.insert("end", f"{it['title']}{ch}{dur}")
            if err:
                info.set(f"Не получилось найти: {err}")
            elif items:
                info.set("Выбери одно или несколько (⌘-клик) и нажми «Скачать выбранные». "
                         "Двойной клик — скачать сразу.")
                lb.selection_set(0)
            else:
                info.set("Ничего не нашлось.")

        def run_search(*_):
            q = qv.get().strip()
            if not q:
                return
            info.set("Ищу…")
            lb.delete(0, "end")

            def work():
                try:
                    items = self.engine.search(q)
                    self.root.after(0, fill, items)
                except Exception as e:  # noqa: BLE001
                    self.root.after(0, fill, [], str(e))
            threading.Thread(target=work, daemon=True).start()

        def take(*_):
            sel = [results[i]["url"] for i in lb.curselection() if i < len(results)]
            if not sel:
                return
            if self.add_urls(sel):
                win.destroy()
                self.set_links("")

        ttk.Button(top, text="Найти", command=run_search).grid(row=0, column=1, padx=(8, 0))
        qe.bind("<Return>", run_search)
        lb.bind("<Double-Button-1>", take)
        lb.bind("<Return>", take)
        bt = ttk.Frame(f)
        bt.grid(row=3, column=0, sticky="e", pady=(8, 0))
        ttk.Button(bt, text="Закрыть", command=win.destroy).pack(side="right")
        ttk.Button(bt, text="⬇  Скачать выбранные", command=take).pack(side="right", padx=8)
        qe.focus_set()
        run_search()

    # ---------- история ----------
    def add_history(self, job, saved):
        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        for path, title, url in saved:
            self.history.insert(0, {"time": now, "title": title, "path": path, "url": url,
                                    "mode": job.mode, "quality": job.quality})
        del self.history[HISTORY_MAX:]
        save_history(self.history)

    def show_history(self):
        win = tk.Toplevel(self.root)
        win.title("История загрузок")
        win.geometry("860x480")
        win.transient(self.root)
        f = ttk.Frame(win, padding=12)
        f.pack(fill="both", expand=True)
        f.columnconfigure(0, weight=1)
        f.rowconfigure(0, weight=1)
        cols = ("time", "title", "where")
        tv = ttk.Treeview(f, columns=cols, show="headings", selectmode="extended")
        for c, text, w in (("time", "Когда", 120), ("title", "Название", 400), ("where", "Где лежит", 200)):
            tv.heading(c, text=text)
            tv.column(c, width=w, anchor="w", stretch=(c == "title"))
        tv.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(f, orient="vertical", command=tv.yview)
        sb.grid(row=0, column=1, sticky="ns")
        tv.configure(yscrollcommand=sb.set)
        note = tk.StringVar()
        ttk.Label(f, textvariable=note, foreground="#666").grid(row=1, column=0, sticky="w", pady=(6, 0))

        def fill():
            tv.delete(*tv.get_children())
            for i, h in enumerate(self.history):
                path = h.get("path", "")
                where = os.path.basename(os.path.dirname(path)) or path
                if not os.path.exists(path):
                    where = "файла уже нет"
                kind = "🎵" if h.get("mode") == "mp3" else "🎬"
                tv.insert("", "end", iid=str(i), values=(h.get("time", ""), f"{kind} {h.get('title', '')}", where))
            note.set(f"Всего: {len(self.history)}" if self.history else "Пока ничего не скачано.")

        def selected():
            return [self.history[int(i)] for i in tv.selection() if int(i) < len(self.history)]

        def reveal(*_):
            items = selected()[:5]
            missing = [h for h in items if not os.path.exists(h.get("path", ""))]
            for h in items:
                if h not in missing:
                    subprocess.run(["open", "-R", h["path"]])
            if missing:
                messagebox.showinfo(APP_NAME, "Этого файла уже нет на месте (удалён, переименован "
                                    "или наушники не подключены). Можно нажать «Скачать снова».", parent=win)

        def again():
            items = selected()
            if not items:
                return
            urls = [h["url"] for h in items if h.get("url")]
            if urls and self.add_urls(urls):
                note.set(f"Добавлено в очередь: {len(urls)} (с текущими настройками окна).")

        def clear():
            if messagebox.askyesno(APP_NAME, "Очистить историю? Сами файлы останутся на месте.", parent=win):
                self.history.clear()
                save_history(self.history)
                fill()

        tv.bind("<Double-Button-1>", reveal)
        bt = ttk.Frame(f)
        bt.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(bt, text="Показать в Finder", command=reveal).pack(side="left")
        ttk.Button(bt, text="Скачать снова", command=again).pack(side="left", padx=8)
        ttk.Button(bt, text="Закрыть", command=win.destroy).pack(side="right")
        ttk.Button(bt, text="Очистить историю", command=clear).pack(side="right", padx=8)
        fill()

    # ---------- проценты при конвертации ----------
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
                left = f" · осталось ~{engine.fmt_time(elapsed * (self.pp_expected - size) / size)}"
            self.status.set(f"{self.cur_prefix}{self.pp_msg}… {pct:.0f}%{left}")
        else:
            self.status.set(f"{self.cur_prefix}{self.pp_msg}…  {engine.fmt_time(elapsed)}")
        self.root.after(500, self.tick)

    # ---------- обновление yt-dlp ----------
    def update(self):
        if self.task or self.queue_running:
            return
        self.task = "ytdlp"
        self.refresh_buttons()
        self.stop_btn.configure(state="disabled")
        self.status.set("Скачиваю свежую версию загрузчика с GitHub…")

        def job():
            try:
                v = update_yt_dlp()
                self.emit("updated", v)
            except Exception as e:  # noqa: BLE001
                self.emit("update_failed", str(e))
            self.emit("idle", None)

        threading.Thread(target=job, daemon=True).start()

    # ---------- обновление самой программы (GitHub) ----------
    def check_app_update(self):
        try:
            info = selfupdate.check(APP_VERSION, ssl_context())
        except Exception:  # noqa: BLE001 — нет сети или GitHub недоступен: молча пропускаем
            return
        if info:
            self.emit("app_update", info)

    def update_app(self):
        info = self.app_update
        if not info or self.task or self.queue_running:
            return
        notes = f"\n\nЧто нового:\n{info['notes'][:600]}" if info["notes"] else ""
        if not messagebox.askyesno(APP_NAME, f"Обновить программу до версии {info['version']}?\n"
                                   f"Размер: {info['size'] // 1_000_000} МБ. После обновления "
                                   f"программа перезапустится.{notes}"):
            return
        self.task = "app"
        self.cancel.clear()
        self.refresh_buttons()
        self.bar["value"] = 0
        self.status.set("Скачиваю новую версию программы…")

        def progress(done, total):
            pct = done / total * 100 if total else 0
            self.emit("progress", (pct, f"Скачиваю версию {info['version']}… {pct:.0f}%"))

        def job():
            try:
                work = os.path.join(SUPPORT_DIR, "update")
                dmg = selfupdate.download(info, ssl_context(), work, progress, self.cancel.is_set)
                self.emit("status", "Устанавливаю новую версию…")
                selfupdate.install(dmg, selfupdate.current_app_path(), os.getpid(),
                                   os.path.join(work, "update.log"))
                self.emit("app_update_ready", info["version"])
            except Exception as e:  # noqa: BLE001
                self.emit("app_update_failed", str(e))
                self.emit("idle", None)

        threading.Thread(target=job, daemon=True).start()

    # ---------- события из фоновых потоков ----------
    def poll(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                self.handle(kind, data)
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def handle(self, kind, data):
        if kind == "progress":
            self.stop_spinner()
            self.bar["value"], text = data
            self.status.set(self.cur_prefix + text)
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
            self.batch_existing.append(data)
            self.write_log("• уже есть в папке, не скачивал: " + os.path.basename(data))
        elif kind == "job_start":
            n = self.batch_done + 1
            self.cur_prefix = f"[{n}/{self.batch_total}] " if self.batch_total > 1 else ""
            self.status.set(f"{self.cur_prefix}Получаю информацию о видео…")
            self.bar["value"] = 0
            self.refresh_buttons()
        elif kind == "job_done":
            job, code, saved, existing = data
            self.batch_done += 1
            self.stop_spinner()
            for path, title, url in saved:
                self.write_log("✓ " + os.path.basename(path)
                               + (f"  →  {os.path.dirname(path)}" if not path.startswith(job.folder) else ""))
            self.batch_saved += saved
            if code not in (0, -1) and not saved:
                self.batch_failed += 1
            if saved:
                self.add_history(job, saved)
            self.refresh_buttons()
        elif kind == "all_done":
            if not self.queue_running:
                self.finish()
        elif kind == "volumes":
            self.volumes = data
            self.render_volumes()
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
            self.task = None
            self.refresh_buttons()

    def finish(self):
        self.stop_spinner()
        self.cur_prefix = ""
        self.refresh_buttons()
        n, e, failed = len(self.batch_saved), len(self.batch_existing), self.batch_failed
        cancelled = self.cancel.is_set()
        self.cancel.clear()
        if cancelled:
            self.status.set(f"Отменено. Успело сохраниться: {n}." if n else "Отменено.")
            return
        if n:
            self.bar["value"] = 100
            parts = [f"Готово! Сохранено: {n}."]
            if e:
                parts.append(f"Уже были в папке: {e}.")
            if failed:
                parts.append(f"Не получилось: {failed} (подробности ниже).")
            self.status.set(" ".join(parts))
        elif e:
            self.bar["value"] = 100
            self.status.set("Это уже есть в папке — заново не скачивал. "
                            "Удали или переименуй старый файл, если нужен новый.")
        else:
            self.status.set("Не получилось скачать (подробности ниже). Если ошибка повторяется — "
                            "нажми «Обновить загрузчик».")
        # уведомление со звуком — можно заниматься своими делами, пока качается
        if n:
            first = os.path.basename(self.batch_saved[0][0])
            text = f"Сохранено: {first}" if n == 1 else f"Сохранено файлов: {n}"
        elif e:
            text = "Уже было в папке — ничего нового"
        else:
            text = "Не получилось скачать"
        engine.notify(APP_NAME, text)


# ---------------------------------------------------------------- проверки без окна

def selftest(url, out, quality_video="720p"):
    """--selftest <ссылка> <папка>: скачивает MP3 (с выравниванием громкости) и MP4."""
    ev = queue.Queue()
    eng = engine.Engine(FFMPEG_DIR, DENO, WORK_DIR, lambda k, d: ev.put((k, d)), threading.Event())
    ok = True
    for mode, q, loud in (("mp3", engine.QUALITIES_MP3[0], True), ("mp4", quality_video, False)):
        job = engine.Job(url=url, mode=mode, quality=q, folder=out, loud=loud)
        rc, saved, existing = eng.run(job)
        print(f"{mode}: rc={rc} files={[os.path.basename(s[0]) for s in saved]} existing={len(existing)}")
        ok = ok and rc == 0 and bool(saved or existing)
    while not ev.empty():
        k, d = ev.get()
        if k == "log":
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
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
