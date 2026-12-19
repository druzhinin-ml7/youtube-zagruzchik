"""Движок YouSave (без окна).

Каждое задание обрабатывается так:
1. yt-dlp скачивает и конвертирует во временную папку на диске Mac;
2. при необходимости вырезаем отрезок и делим на треки по главам (ffmpeg, без перекодирования);
3. готовые файлы копируются в выбранную папку (например, на наушники) с процентами.
"""

import os
import plistlib
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass

import yt_dlp
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import DownloadCancelled

# ---------------------------------------------------------------- ссылки и время

URL_RE = re.compile(r"https?://[^\s<>\"']+")


def find_urls(text):
    return [u.rstrip(").,;") for u in URL_RE.findall(text or "")]


def parse_time(text):
    """«1:02:03», «12:30», «90» → секунды. Пусто → None. Ошибка → ValueError."""
    text = (text or "").strip().replace(".", ":").replace(",", ":")
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3 or not all(p.isdigit() for p in parts):
        raise ValueError(text)
    sec = 0
    for p in parts:
        sec = sec * 60 + int(p)
    return float(sec)


def fmt_time(sec):
    sec = int(sec or 0)
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_size(n):
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return f"{n:.0f} {unit}" if unit in ("Б", "КБ") else f"{n:.1f} {unit}".replace(".", ",")
        n /= 1024


# ---------------------------------------------------------------- «чистые» названия

EMOJI = "[\U0001F000-\U0001FAFF←-⇿⌀-⏿①-➿⬀-⯿️‍⃣]"
JUNK = (r"(?i)[\(\[]\s*(?:official\s*(?:music\s*)?(?:video|audio|clip|lyric\s*video|visualizer)|"
        r"lyrics?|lyric\s*video|audio|video|hd|hq|4k|8k|mv|клип|официальный\s+клип|премьера(?:\s+клипа)?)"
        r"\s*[\)\]]")
CLEAN_RULES = [
    (r"#[^\s#]+", ""),            # хэштеги
    (r"(?<![\w.])@[\w.\-]+", ""),  # @каналы
    (EMOJI, ""),                  # эмодзи
    (JUNK, ""),                   # (Official Video), [Lyrics], (Клип)…
    (r"\s*[|•]\s*$", ""),         # хвостовые разделители
    (r"\s{2,}", " "),
    (r"^[\s\-–—|•]+|[\s\-–—|•]+$", ""),
]


def clean_text(text):
    text = unicodedata.normalize("NFKC", text or "")   # 𝐒𝐨𝐧𝐠𝐬 → Songs, ｆｕｌｌ → full
    for pattern, repl in CLEAN_RULES:
        text = re.sub(pattern, repl, text)
    return text.strip() or "Без названия"


# yt-dlp заменяет запрещённые символы «широкими» (： ｜ ？) — на плеерах это выглядит странно
WIDE = {"：": " -", "｜": "-", "？": "", "＂": "'", "／": "-", "＼": "-", "＊": "", "＜": "", "＞": ""}


def plain_name(name):
    for k, v in WIDE.items():
        name = name.replace(k, v)
    return re.sub(r"\s{2,}", " ", name).strip()


def safe_name(text, limit=100):
    text = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" .")
    return (text[:limit].rstrip(" .") or "Без названия")


# ---------------------------------------------------------------- задание

QUALITIES_MP3 = ["320 kbps (лучшее)", "192 kbps", "128 kbps (меньше размер)"]
QUALITIES_MP4 = ["1080p", "720p", "480p", "Максимальное (до 4K)"]


@dataclass
class Job:
    url: str
    mode: str                 # "mp3" | "mp4"
    quality: str
    folder: str
    playlist: bool = False
    split: bool = False       # делить на треки по главам (MP3)
    loud: bool = False        # выровнять громкость (MP3)
    clean: bool = True        # убрать хэштеги/эмодзи из названий
    cut_start: float = None
    cut_end: float = None
    label: str = ""           # название для списка (если известно заранее, например из поиска)

    @property
    def ext(self):
        return self.mode

    @property
    def kbps(self):
        return int(self.quality.split()[0]) if self.mode == "mp3" else 0

    @property
    def has_cut(self):
        return self.cut_start is not None or self.cut_end is not None


def build_args(job, ffmpeg_dir, deno, workdir):
    out = "%(playlist_index&{:02d} - |)s%(title)s.%(ext)s" if job.playlist else "%(title)s.%(ext)s"
    args = [
        "--ignore-config", "--ffmpeg-location", ffmpeg_dir,
        "--no-js-runtimes", "--js-runtimes", f"deno:{deno}",
        "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg",
        "--yes-playlist" if job.playlist else "--no-playlist",
        "--ignore-errors", "--windows-filenames",
        # если сервер YouTube молчит — 15 с на попытку и 5 попыток (≈1,5 мин), а не 10×20 с (≈5 мин)
        "--socket-timeout", "15", "--retries", "5", "--fragment-retries", "5",
        "-P", workdir, "-o", out,
    ]
    if job.mode == "mp3":
        args += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", f"{job.kbps}K"]
        if job.loud:
            # выравнивание громкости по стандарту стримингов (−14 LUFS), без перегруза
            args += ["--postprocessor-args",
                     "ExtractAudio:-af loudnorm=I=-14:TP=-2:LRA=11,aresample=44100"]
    else:
        if job.quality.startswith("Макс"):
            fmt = "bv*+ba/b"
        else:
            h = job.quality.rstrip("p")
            fmt = (f"bv*[vcodec^=avc1][height<={h}]+ba[ext=m4a]/"
                   f"b[ext=mp4][height<={h}]/bv*[height<={h}]+ba/b[height<={h}]/b")
        args += ["-f", fmt, "--merge-output-format", "mp4"]
    return args


# ---------------------------------------------------------------- сообщения yt-dlp

ERRORS_RU = [
    (r"Private video|This video is private", "Это закрытое (приватное) видео — автор не разрешил его смотреть, скачать нельзя."),
    (r"confirm your age|age-restricted|inappropriate for some users",
     "Видео с ограничением 18+: YouTube пускает к нему только после входа в аккаунт — скачать не получится."),
    (r"not a bot|confirm you.re not a bot",
     "YouTube решил, что качает робот, и временно не отдаёт видео. Подождите 10–15 минут и попробуйте снова."),
    (r"members[- ]only|Join this channel|available to this channel's members",
     "Видео только для платных подписчиков канала — скачать нельзя."),
    (r"copyright|blocked it on copyright grounds", "Видео заблокировано правообладателем — скачать нельзя."),
    (r"not available in your country|geo.?restrict|uploader has not made this video available",
     "Видео недоступно в нашей стране."),
    (r"Premieres in|Premiere will begin|live event will begin|This live event will",
     "Это видео ещё не вышло (премьера или трансляция начнётся позже). Попробуйте после начала."),
    (r"is live|live stream|livestream is", "Сейчас идёт прямая трансляция — скачать можно будет, когда она закончится."),
    (r"Video unavailable|This video has been removed|account associated with this video has been terminated|"
     r"This video is no longer available|does not exist",
     "Видео недоступно — его удалили или закрыли. Проверьте ссылку, открыв её в браузере."),
    (r"Requested format is not available|No video formats found",
     "У этого видео нет нужного качества. Выберите другое качество в «Настройках» и попробуйте снова."),
    (r"HTTP Error 429|Too Many Requests",
     "YouTube временно ограничил скачивание (слишком много запросов). Подождите 10–15 минут и попробуйте снова."),
    (r"HTTP Error 403|Forbidden",
     "YouTube не отдал файл (ошибка 403). Внизу слева у «Модуль YouTube» нажмите «Проверить», потом закройте и снова откройте программу."),
    (r"Unsupported URL|is not a valid URL|no suitable extractor",
     "Это не похоже на ссылку на видео. Скопируйте ссылку из адресной строки браузера или кнопкой «Поделиться» на YouTube."),
    (r"googlevideo\.com.*(Read timed out|timed out)|Read timed out.*Giving up",
     "Сервер YouTube, где лежит это видео, не отвечает через ваше подключение. Другие видео при этом "
     "могут качаться нормально. Обычно помогает VPN или прокси: включите его и попробуйте снова."),
    (r"Unable to download webpage|urlopen error|Temporary failure in name resolution|Name or service not known|"
     r"timed out|Connection reset|Network is unreachable|nodename nor servname|Failed to resolve|"
     r"Connection refused|RemoteDisconnected|IncompleteRead|\bSSL\b|SSLError|CERTIFICATE_VERIFY",
     "Нет связи с YouTube. Проверьте, работает ли интернет (откройте любой сайт), и попробуйте снова."),
    (r"No space left on device|Errno 28", "На диске Mac закончилось место — удалите ненужные файлы и попробуйте снова."),
    (r"Signature extraction failed|nsig|Unable to extract|player response|Some formats may be missing",
     "YouTube что-то поменял у себя. Внизу слева у «Модуль YouTube» нажмите «Проверить», потом закройте и снова откройте программу. Если не помогло — исправление обычно выходит за несколько дней, программа сама его скачает."),
    (r"ffmpeg|Postprocessing|Conversion failed",
     "Файл скачался, но не получилось его обработать. Попробуйте ещё раз или выберите другое качество."),
]


def explain_error(msg):
    """Английское сообщение yt-dlp → понятное объяснение на русском."""
    text = re.sub(r"^(ERROR:\s*)?(\[[^\]]+\]\s*)?([\w-]{11}:\s*)?", "", (msg or "").strip())
    for pattern, ru in ERRORS_RU:
        if re.search(pattern, text, re.I):
            return ru
    short = text if len(text) < 160 else text[:157] + "…"
    return f"Не получилось скачать. Подробности: {short}"


_RETRY_RE = re.compile(r"Got error:.*Retrying(?: fragment \d+)? \((\d+)/(\d+)\)")


class Logger:
    def __init__(self, emit):
        self.emit = emit

    def debug(self, msg):
        # «[download] Got error: … Retrying (2/5)…» — сервер не отвечает, yt-dlp пробует снова
        m = _RETRY_RE.search(msg or "")
        if m:
            self.emit("retry", (int(m.group(1)), int(m.group(2))))

    def info(self, msg):
        pass

    def warning(self, msg):
        pass  # предупреждения yt-dlp пользователю не нужны

    def error(self, msg):
        raw = re.sub(r"\s+", " ", re.sub(r"\x1b\[[0-9;]*m", "", msg or "")).strip()
        self.emit("error", (explain_error(msg), raw))


class _Capture(PostProcessor):
    """После всех этапов yt-dlp запоминаем путь, название и главы готового файла."""

    def __init__(self, sink):
        super().__init__()
        self.sink = sink

    def run(self, info):
        self.sink.append({
            "path": info.get("filepath"),
            "title": info.get("title") or "",
            "chapters": info.get("chapters") or [],
            "url": info.get("webpage_url") or info.get("original_url") or "",
        })
        return [], info


class _CleanTitle(PostProcessor):
    """До скачивания: убираем из названия хэштеги, эмодзи, «жирные» буквы, (Official Video)…"""

    def run(self, info):
        if info.get("title"):
            info["title"] = clean_text(info["title"])
        return [], info


class Cancelled(Exception):
    pass


class DeliverError(Exception):
    pass


class DeviceGone(Exception):
    """Наушники/флешку отключили, пока шла запись."""

    def __init__(self, name):
        super().__init__(name)
        self.name = name


def volume_of(folder):
    parts = os.path.normpath(folder).split(os.sep)
    return os.sep.join(parts[:3]) if len(parts) >= 3 and parts[1] == "Volumes" else None


def volume_missing(folder):
    vol = volume_of(folder)
    return vol is not None and not os.path.ismount(vol)


# ---------------------------------------------------------------- исполнитель

class Engine:
    def __init__(self, ffmpeg_dir, deno, work_root, emit, cancel_event):
        self.ffmpeg_dir = ffmpeg_dir
        self.ffmpeg = os.path.join(ffmpeg_dir, "ffmpeg")
        self.deno = deno
        self.work_root = work_root
        self.emit = emit
        self.cancel = cancel_event
        self._tl = threading.local()   # у каждой загрузки — свой флаг «отменить» (см. run)

    def _cancel_ev(self):
        return getattr(self._tl, "cancel", None) or self.cancel

    # --- поиск по названию
    def search(self, query, count=12):
        opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True,
                "logger": Logger(lambda *a: None)}
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(f"ytsearch{count}:{query}", download=False)
        out = []
        for e in res.get("entries") or []:
            vid = e.get("id")
            if not vid:
                continue
            out.append({
                "title": e.get("title") or "",
                "channel": e.get("channel") or e.get("uploader") or "",
                "duration": e.get("duration"),
                "url": f"https://www.youtube.com/watch?v={vid}",
            })
        return out

    # --- одно задание
    def run(self, job):
        """Возвращает (код, [(путь, название, url)], [уже были], [спасённые]).
        «Спасённые» — готовые файлы, которые не удалось записать, потому что отключили наушники:
        они лежат во временной папке и ждут, куда их сохранить (см. deliver_rescued)."""
        # Запоминаем флаг отмены именно этой загрузки: если её отменили, а следом начали новую,
        # старая всё равно увидит свой флаг и бросит работу.
        cancel = self.cancel
        self._tl.cancel = cancel
        work = os.path.join(self.work_root, uuid.uuid4().hex[:8])
        os.makedirs(work, exist_ok=True)
        captured, existing, rescued = [], [], []
        try:
            opts = yt_dlp.parse_options(build_args(job, self.ffmpeg_dir, self.deno, work)).ydl_opts
            opts.update({
                "logger": Logger(self.emit),
                "progress_hooks": [lambda d: self._on_progress(d, cancel)],
                "postprocessor_hooks": [lambda d: self._on_pp(d, job, cancel)],
                "noprogress": True,
            })
            with yt_dlp.YoutubeDL(opts) as ydl:
                if not job.has_cut:
                    ydl.params["match_filter"] = self._skip_existing(ydl, job, existing)
                if job.clean:
                    ydl.add_post_processor(_CleanTitle(), when="pre_process")
                ydl.add_post_processor(_Capture(captured), when="after_move")
                code = ydl.download([job.url])

            saved = []
            for item in captured:
                self._check_cancel()
                if not item["path"] or not os.path.exists(item["path"]):
                    continue
                try:
                    final = self._finish_item(job, item, work, existing)
                except (Cancelled, DownloadCancelled):
                    raise
                except DeviceGone as e:
                    rescued.append(self._rescue(item, job, e.name))
                    continue
                except OSError as e:
                    if volume_missing(job.folder):
                        rescued.append(self._rescue(item, job, os.path.basename(volume_of(job.folder))))
                        continue
                    self.emit("error", f"Не получилось сохранить «{item['title']}»: {e.strerror or e}")
                    code = code or 1
                    continue
                except Exception as e:  # noqa: BLE001
                    self.emit("error", f"Не получилось обработать «{item['title']}»: {e}")
                    code = code or 1
                    continue
                if final:
                    saved.append((final, item["title"], item["url"] or job.url))
            return code, saved, existing, rescued
        except (DownloadCancelled, Cancelled):
            return -1, [], existing, rescued
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _rescue(self, item, job, name):
        """Переносим готовые файлы задания в «спасённые», чтобы не потерять скачанное."""
        src = item.get("_outputs") or [item["path"]]
        box = os.path.join(os.path.dirname(self.work_root), "rescued", uuid.uuid4().hex[:8])
        os.makedirs(box, exist_ok=True)
        files = []
        for p in src:
            if os.path.exists(p):
                dest = os.path.join(box, os.path.basename(p))
                shutil.move(p, dest)
                files.append(dest)
        return {"title": item["title"], "url": item["url"] or job.url, "files": files,
                "subdir": item.get("_subdir"), "suffix": item.get("_suffix", ""), "device": name,
                "box": box}

    def deliver_rescued(self, r, folder, existing=None):
        """Сохранить «спасённые» файлы в выбранную папку."""
        final = self._deliver(r["files"], folder, r["subdir"], r["suffix"], existing if existing is not None else [])
        shutil.rmtree(r["box"], ignore_errors=True)
        return final

    def _finish_item(self, job, item, work, existing):
        """Отрезок → треки по главам → копирование в выбранную папку."""
        outputs, subdir = [item["path"]], None
        if job.has_cut:
            self._cut(item["path"], job.cut_start, job.cut_end)
        if job.split and job.mode == "mp3" and not job.has_cut:
            chapters = item["chapters"]
            if len(chapters) >= 2:
                subdir = safe_name(plain_name(os.path.splitext(os.path.basename(item["path"]))[0]))
                outputs = self._split(item["path"], chapters, item["title"], job.clean,
                                      os.path.join(work, "_tracks", subdir))
                os.remove(item["path"])
                self.emit("log", f"✂ «{item['title']}»: {len(outputs)} треков по главам")
            else:
                self.emit("log", f"• «{item['title']}»: в видео нет глав — сохраняю одним файлом")
        suffix = ""
        if job.has_cut:
            end = fmt_time(job.cut_end) if job.cut_end else "конец"
            suffix = f" ({fmt_time(job.cut_start or 0)}–{end})".replace(":", ".")
        item["_outputs"], item["_subdir"], item["_suffix"] = outputs, subdir, suffix
        if volume_missing(job.folder):
            raise DeviceGone(os.path.basename(volume_of(job.folder)))
        try:
            return self._deliver(outputs, job.folder, subdir, suffix, existing)
        except DeliverError as e:
            fallback = os.path.expanduser("~/Downloads")
            self.emit("log", f"⚠ {e} — сохраняю в «Загрузки» на Mac")
            return self._deliver(outputs, fallback, subdir, suffix, existing)

    # --- yt-dlp: прогресс скачивания
    def _check_cancel(self):
        if self._cancel_ev().is_set():
            raise Cancelled()

    def _on_progress(self, d, cancel):
        if cancel.is_set():
            raise DownloadCancelled()
        if d.get("status") != "downloading":
            return
        info = d.get("info_dict") or {}
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        pct = d.get("downloaded_bytes", 0) / total * 100 if total else 0
        action = "Скачиваю"
        if info.get("requested_formats"):
            action = "Скачиваю звук" if info.get("vcodec") == "none" else "Скачиваю видео"
        eta = d.get("eta")
        tail = f"Осталось примерно {fmt_time(eta)}" if eta and eta > 3 else ""
        # (проценты, что делаю, подробности, этап, название)
        self.emit("progress", (pct, action, tail, "dl", info.get("title") or ""))

    # --- yt-dlp: этапы обработки (для MP3 считаем проценты по размеру файла)
    def _on_pp(self, d, job, cancel):
        if cancel.is_set():
            raise DownloadCancelled()
        names = {"ExtractAudio": "Готовлю MP3-файл", "Merger": "Собираю видео",
                 "EmbedThumbnail": "Добавляю обложку"}
        pp = d.get("postprocessor")
        msg = names.get(pp)
        if not msg:
            return
        if d.get("status") == "finished":
            self.emit("pp_end", None)
            return
        if d.get("status") != "started":
            return
        info = d.get("info_dict") or {}
        src = info.get("filepath") or ""
        watch, expected = None, 0
        if pp == "ExtractAudio" and src and info.get("duration") and job.kbps:
            watch = os.path.splitext(src)[0] + ".mp3"
            expected = info["duration"] * job.kbps * 1000 / 8
        self.emit("pp_start", (msg, watch, expected))

    def _skip_existing(self, ydl, job, existing):
        def check(info, *, incomplete=False):
            if incomplete:
                return None
            try:
                name = plain_name(os.path.splitext(os.path.basename(ydl.prepare_filename(info)))[0])
            except Exception:  # noqa: BLE001
                return None
            for target in (os.path.join(job.folder, f"{name}.{job.ext}"),
                           os.path.join(job.folder, safe_name(name)) if job.split else None):
                if target and os.path.exists(target):
                    existing.append(target)
                    self.emit("exists", target)
                    return "уже есть в папке"
            return None
        return check

    # --- ffmpeg без перекодирования
    def _ffmpeg(self, *args):
        self._check_cancel()
        res = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *args],
                             capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError("ffmpeg: " + (res.stderr.strip().splitlines() or ["ошибка"])[-1])

    def _cut(self, path, start, end):
        self.emit("pp_start", ("Вырезаю отрезок", None, 0))
        base, ext = os.path.splitext(path)
        tmp = f"{base}.cut{ext}"
        args = ["-ss", str(start or 0)]
        if end:
            args += ["-t", str(max(0.5, end - (start or 0)))]
        self._ffmpeg(*args, "-i", path, "-map", "0", "-c", "copy", tmp)
        os.replace(tmp, path)
        self.emit("pp_end", None)

    def _split(self, src, chapters, album, clean, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        n = len(chapters)
        outputs = []
        for i, ch in enumerate(chapters, 1):
            self._check_cancel()
            self.emit("progress", ((i - 1) / n * 100, "Делю на песни", f"Песня {i} из {n}", "conv", None))
            title = (ch.get("title") or "").strip()
            title = clean_text(title) if clean and title else (title or f"Трек {i}")
            dest = os.path.join(out_dir, f"{i:02d} - {safe_name(title, 90)}.mp3")
            start, end = float(ch.get("start_time") or 0), float(ch.get("end_time") or 0)
            args = ["-ss", f"{start:.3f}"]
            if end > start:
                args += ["-t", f"{end - start:.3f}"]
            self._ffmpeg(*args, "-i", src, "-map", "0", "-c", "copy", "-id3v2_version", "3",
                         "-metadata", f"title={title}", "-metadata", f"track={i}/{n}",
                         "-metadata", f"album={album}", dest)
            outputs.append(dest)
        self.emit("progress", (100, "Делю на песни", f"Готово: {n} песен", "conv", None))
        return outputs

    # --- доставка в выбранную папку
    def _deliver(self, outputs, folder, subdir, suffix, existing):
        os.makedirs(folder, exist_ok=True)
        dest_dir = os.path.join(folder, subdir) if subdir else folder
        if subdir and os.path.exists(dest_dir):
            existing.append(dest_dir)
            self.emit("exists", dest_dir)
            return None
        total = sum(os.path.getsize(p) for p in outputs)
        free = shutil.disk_usage(folder).free
        if total > free - 5 * 1024 * 1024:
            raise DeliverError(f"не хватает места: нужно {fmt_size(total)}, свободно {fmt_size(free)}")
        os.makedirs(dest_dir, exist_ok=True)
        same_disk = os.stat(outputs[0]).st_dev == os.stat(dest_dir).st_dev
        label = os.path.basename(folder.rstrip("/")) or folder
        done, finals = 0, []
        for src in outputs:
            base, ext = os.path.splitext(os.path.basename(src))
            base = plain_name(base)
            dest = self._unique(os.path.join(dest_dir, base + suffix + ext))
            if same_disk:
                os.replace(src, dest)
            else:
                done = self._copy(src, dest, done, total, label)
                os.remove(src)
            finals.append(dest)
        return dest_dir if subdir else finals[0]

    def _copy(self, src, dest, done, total, label):
        tmp = dest + ".part"
        try:
            with open(src, "rb") as fi, open(tmp, "wb") as fo:
                while True:
                    if self._cancel_ev().is_set():
                        raise Cancelled()
                    buf = fi.read(1024 * 1024)
                    if not buf:
                        break
                    fo.write(buf)
                    done += len(buf)
                    pct = done / total * 100 if total else 100
                    self.emit("progress", (pct, f"Записываю на «{label}»", "", "write", None))
            os.replace(tmp, dest)
        except BaseException as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            if isinstance(e, OSError) and volume_missing(dest):
                raise DeviceGone(os.path.basename(volume_of(dest))) from e
            raise
        return done

    @staticmethod
    def _unique(path):
        if not os.path.exists(path):
            return path
        base, ext = os.path.splitext(path)
        i = 2
        while os.path.exists(f"{base} ({i}){ext}"):
            i += 1
        return f"{base} ({i}){ext}"


# ---------------------------------------------------------------- внешние диски (наушники, флешки)

_volume_cache = {}


def external_volumes():
    """Подключённые внешние диски: [(имя, путь, свободно_байт)]. Образы DMG не считаются."""
    found = []
    try:
        names = sorted(os.listdir("/Volumes"))
    except OSError:
        return found
    for name in names:
        path = os.path.join("/Volumes", name)
        if not os.path.ismount(path) or os.path.realpath(path) == "/":
            continue
        try:
            dev = os.stat(path).st_dev
        except OSError:
            continue
        key = (path, dev)
        if key not in _volume_cache:
            ok = False
            try:
                raw = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", path],
                                     capture_output=True, timeout=5).stdout
                info = plistlib.loads(raw) if raw else {}
                ok = (not info.get("Internal", True)
                      and (info.get("BusProtocol") != "Disk Image"
                           or os.environ.get("YTZ_TEST_DISK_IMAGES") == "1")
                      and info.get("VirtualOrPhysical") != "Virtual")
            except Exception:  # noqa: BLE001
                ok = False
            _volume_cache[key] = ok
        if _volume_cache[key]:
            try:
                found.append((name, path, shutil.disk_usage(path).free))
            except OSError:
                pass
    return found


def kill_helpers():
    """Сразу останавливает наши ffmpeg/ffprobe/deno (перекодирование MP3, склейка видео, разгадка YouTube).
    Трогаем только процессы, запущенные самой программой."""
    subprocess.run(["/usr/bin/pkill", "-9", "-P", str(os.getpid()), "^(ffmpeg|ffprobe|deno)$"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def notify(title, text):
    """Уведомление macOS со звуком."""
    def q(s):
        return s.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.Popen(["/usr/bin/osascript", "-e",
                      f'display notification "{q(text)}" with title "{q(title)}" sound name "Glass"'],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen(["/usr/bin/afplay", "/System/Library/Sounds/Glass.aiff"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- уборка

LEFTOVER_EXT = {".webm", ".m4a", ".opus", ".jpg", ".jpeg", ".webp", ".png", ".mkv", ".part", ".ytdl"}


def scan_leftovers(folder):
    """Остатки прерванных загрузок старых версий: «Песня.webm», «Песня.jpg» рядом с «Песня.mp3»,
    а также недокачанные *.part / *.ytdl / *.temp.*. Возвращает [(путь, размер)]."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    finished = {os.path.splitext(n)[0] for n in names if n.lower().endswith((".mp3", ".mp4"))}
    found = []
    for n in names:
        base, ext = os.path.splitext(n)
        ext = ext.lower()
        junk = ext in (".part", ".ytdl") or ".temp." in n or base.endswith(".temp")
        if not junk and ext in LEFTOVER_EXT:
            stem = re.sub(r"\.f\d+$", "", base)  # «Песня.f251.webm»
            junk = base in finished or stem in finished
        if junk:
            path = os.path.join(folder, n)
            if os.path.isfile(path):
                try:
                    found.append((path, os.path.getsize(path)))
                except OSError:
                    pass
    return found


def move_to_trash(paths):
    """В Корзину (не навсегда) — через Finder-совместимый вызов macOS."""
    from Foundation import NSFileManager, NSURL
    fm = NSFileManager.defaultManager()
    moved = 0
    for p in paths:
        ok, _, _ = fm.trashItemAtURL_resultingItemURL_error_(NSURL.fileURLWithPath_(p), None, None)
        moved += bool(ok)
    return moved


def cleanup_work(work_root, older_than=12 * 3600):
    """Удаляет временные папки заданий, брошенные при аварийном закрытии программы."""
    now = time.time()
    try:
        entries = os.listdir(work_root)
    except OSError:
        return
    for n in entries:
        path = os.path.join(work_root, n)
        try:
            if now - os.path.getmtime(path) > older_than:
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
        except OSError:
            pass
