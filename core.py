"""
Ядро автокомментатора: настройки, генерация через Claude Code, работа с Telegram.
Telegram-клиент живёт в отдельном потоке со своим asyncio-циклом, а наружу (в окно)
отдаёт события через очередь.
"""
import asyncio
import base64
import itertools
import json
import logging
import mimetypes
import os
import queue
import random
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient, connection, events, errors, utils

VERSION = "0.5.17"
REPO = "NotoBoto/tg-autocomment"   # отсюда берутся обновления (GitHub Releases)

# Установленная версия (.exe из установщика) хранит данные в %APPDATA% — обновление и
# переустановка их не трогают. Запуск из исходников — всё рядом с app.py, как раньше.
FROZEN = getattr(sys, "frozen", False)
RES = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))   # файлы внутри программы
BASE = (Path(os.environ.get("APPDATA") or Path.home()) / "TG Autocomment") if FROZEN else Path(__file__).parent
BASE.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = BASE / "config.json"
LEGACY_DONE_FILE = BASE / "done_posts.txt"   # до профилей был один общий файл
MEDIA_DIR = BASE / "_post_media"
REPORT_FILE = BASE / "comments.jsonl"   # отчёт: все опубликованные комментарии всех профилей

IMAGE_EXT = {".jpg", ".jpeg", ".jfif", ".png", ".webp", ".gif", ".bmp", ".mp4"}
MODELS = ["sonnet", "opus", "haiku"]          # для Claude Code
API_MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5"]
API_PRICES = {  # $ за 1M токенов: вход / выход
    "claude-opus-5-5": "$4 / $20", "claude-sonnet-5-5": "$2 / $10", "claude-haiku-4-5": "$1 / $5"}
GEMINI_API_DEFAULT = "gemini-flash-latest"

# Страховка поверх вашего промпта: модель сама отказывается от тяжёлых тем
SKIP_RULE = (
    "\n\nВАЖНО: если пост о смерти, трагедии, катастрофе, болезни, войне "
    "или другой тяжёлой теме — ответь ровно одним словом SKIP."
)

DEFAULTS = {
    "name": "Основной",            # название профиля (аккаунта) в окне
    "enabled": True,               # запускать ли профиль кнопкой «▶ Запустить»
    "api_id": "",                  # своё приложение Telegram; пусто — встроенное (если есть в сборке)
    "api_hash": "",
    "session_name": "my_account",
    "proxy_mode": "system",        # прокси для Telegram: system (из VPN/Windows) | custom | none
    "proxy": "",                   # для custom: socks5://…, http://… или ссылка MTProxy
    "channels": [],                # каналы, за которыми следим
    "backend": "zai",              # zai (бесплатно, без VPN) | claude_code | api (Anthropic) | gemini_cli (Antigravity) | gemini_api
                                   # | codex | openai_api | openai_compat
                                   # | pastes — без нейросети, случайная паста из списка
    "model": "sonnet",
    "api_key": "",
    "api_model": "claude-opus-5-5",
    "gemini_model": "",            # модель Antigravity; пусто — по умолчанию
    "gemini_api_key": "",
    "gemini_api_model": "gemini-flash-latest",
    "codex_model": "",             # модель Codex; пусто — по умолчанию для аккаунта
    "openai_api_key": "",
    "openai_api_model": "gpt-5.5",
    "compat_base_url": "http://localhost:1234/v1",   # своя модель: OpenAI-совместимый сервер (LM Studio…)
    "compat_api_key": "",          # большинству локальных серверов не нужен
    "compat_model": "",
    "zai_api_key": "",             # Z.ai: бесплатный ключ с z.ai, работает из России без VPN
    "zai_model": "glm-4.7-flash",
    "prompt_file": "prompt.txt",
    "images_dir": "images",
    "attach_image_chance": 1.0,
    "delay_min_sec": 20,
    "delay_max_sec": 90,
    "confirm_before_post": True,
    "publish_mode": "delayed",     # автоматический режим: delayed — пауза и комментарий | instant — сразу
                                   # заготовка, потом её текст заменяется сгенерированным
    "instant_comments": ["Интересно", "О, любопытно", "Хм", "Ого"],
    "poll_channels": False,        # только при «Моментально»: не ждать уведомления Telegram, а самим
    "poll_interval_sec": 3,        # спрашивать последний пост каналов раз в столько секунд
    "pastes": [],                  # готовые комментарии для режима без нейросети (могут быть многострочными)
    "skip_keywords": ["погиб", "умер", "скончал", "теракт", "катастроф",
                      "траур", "соболезн", "жертв", "пожар", "убит"],
    "claude_timeout_sec": 120,
    "send_post_images": False,
    "max_post_images": 4,
}

log = logging.getLogger("autocomment")

class CommentsClosedError(Exception):
    """Комментарий ушёл в группу обсуждения, но не под пост: копию поста в группе уже удалили."""


# Почему Telegram не принял комментарий — по-человечески
SEND_ERRORS = {
    errors.MsgIdInvalidError: "У поста нет обсуждения (комментарии выключены)",
    CommentsClosedError: "Комментарии к посту закрыты",
    errors.ChatWriteForbiddenError: "Аккаунту нельзя писать в группе обсуждения",
    errors.ChatGuestSendForbiddenError: "Писать в обсуждении могут только участники группы — "
                                        "вступите в неё этим аккаунтом",
    errors.ChannelPrivateError: "Нет доступа к группе обсуждения: аккаунт забанен или группа закрыта",
    errors.UserBannedInChannelError: "Telegram запретил аккаунту писать в группах — обычно это "
                                     "спам-блок, подробности у @SpamBot",
    errors.PeerFloodError: "Telegram ограничил аккаунт за подозрение в спаме — подробности у @SpamBot",
    errors.ChatRestrictedError: "Группа обсуждения ограничена Telegram",
    errors.ChatSendPlainForbiddenError: "В группе обсуждения нельзя писать без картинки",
    errors.FrozenMethodInvalidError: "Telegram заморозил аккаунт — подробности у @SpamBot",
    errors.MediaCaptionTooLongError: "Комментарий длиннее 1024 символов — в подпись к картинке не помещается",
    errors.MessageTooLongError: "Комментарий длиннее 4096 символов — Telegram такие не принимает",
}


def send_error_text(e: Exception) -> str:
    return next((text for cls, text in SEND_ERRORS.items() if isinstance(e, cls)), f"Не удалось отправить: {e}")
CAPTION_LIMIT = 1024   # подпись к картинке; обычное сообщение — до MESSAGE_LIMIT
MESSAGE_LIMIT = 4096
# Писать можно, а прикладывать картинки нет — тогда комментарий уходит без картинки
MEDIA_FORBIDDEN = (errors.ChatSendMediaForbiddenError, errors.ChatSendPhotosForbiddenError,
                   errors.ChatSendVideosForbiddenError, errors.ChatSendGifsForbiddenError)


# ---------- настройки ----------
# config.json: {"profiles": [профиль, …], "current": id профиля, открытого в окне,
#               "close_to_tray": bool, "auto_update": bool, "tray_notify": bool, "report_fields": [str] | None}.
# Профиль — один аккаунт Telegram со всеми своими настройками (ключи из DEFAULTS + "id").

# «Моментально» и паузы короче MIN_DELAY_SEC — по паролю: в открытом коде лежит только его хэш
MIN_DELAY_SEC = 5
POLL_MIN_SEC = 0.1  # проверка каналов (poll_interval_sec) — не чаще


class PollPace:
    """Темп проверки каналов. Telegram попросил подождать — проверяем вдвое реже; CALM_SEC без таких
    просьб — вдвое чаще, пока не вернёмся к заданному интервалу."""
    MAX_SEC = 60.0
    CALM_SEC = 120.0

    def __init__(self, base: float):
        self.base = self.cur = base
        self.calm_since = time.monotonic()

    def set_base(self, base: float):
        if base != self.base:   # интервал поменяли в настройках — начинаем с него
            self.base = self.cur = base
            self.calm_since = time.monotonic()

    def flood(self, now: float) -> float:
        self.cur = max(self.base, min(self.MAX_SEC, self.cur * 2))
        self.calm_since = now
        return self.cur

    def calm(self, now: float) -> bool:
        """Проверка прошла без просьб подождать. True — интервал только что уменьшили."""
        if self.cur <= self.base or now - self.calm_since < self.CALM_SEC:
            return False
        self.cur = max(self.base, self.cur / 2)
        self.calm_since = now
        return True
FAST_SALT = bytes.fromhex("00a3e487fecaf4139bca83589943d2da")
FAST_HASH = bytes.fromhex("7fa2d7754180f32bc65c04c0a1a3d8b84898d31ff06e3515296fa62bcad0d188")
FAST_ITERATIONS = 600_000   # медленный хэш — перебирать пароль дольше


def check_fast_password(password: str) -> bool:
    import hashlib
    import hmac
    got = hashlib.pbkdf2_hmac("sha256", password.encode(), FAST_SALT, FAST_ITERATIONS)
    return hmac.compare_digest(got, FAST_HASH)


def restrict_fast(cfg: dict) -> bool:
    """Без пароля: публикация с задержкой и паузы от MIN_DELAY_SEC. True — что-то пришлось поменять."""
    old = (cfg.get("publish_mode"), cfg.get("delay_min_sec"), cfg.get("delay_max_sec"))
    cfg["publish_mode"] = "delayed"
    for k in ("delay_min_sec", "delay_max_sec"):
        try:
            cfg[k] = max(MIN_DELAY_SEC, int(cfg.get(k, MIN_DELAY_SEC)))
        except (TypeError, ValueError):
            cfg[k] = DEFAULTS[k]
    return old != (cfg["publish_mode"], cfg["delay_min_sec"], cfg["delay_max_sec"])


def load_config() -> dict:
    data = {}
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            log.error("config.json повреждён (%s) — взяты значения по умолчанию", e)
    if "profiles" not in data:   # старый конфиг с одним аккаунтом → профиль «Основной»
        data = {"profiles": [dict(data, id="main")], "current": "main"}
        if LEGACY_DONE_FILE.exists() and not done_file({"id": "main"}).exists():
            LEGACY_DONE_FILE.rename(done_file({"id": "main"}))
    if CONFIG_FILE.exists():   # профиль из версии, где выбора нейросети ещё не было, работал через Claude Code
        data["profiles"] = [p if "backend" in p else dict(p, backend="claude_code") for p in data["profiles"]]
    profiles = [normalize_profile(p) for p in data["profiles"]] or [normalize_profile({"id": "main"})]
    fast = bool(data.get("fast_unlocked"))
    if not fast:
        for p in profiles:
            if restrict_fast(p):
                log.info("Аккаунт «%s»: «Моментально» и паузы меньше %s сек доступны по паролю — "
                         "включена публикация с задержкой от %s сек", p.get("name"), MIN_DELAY_SEC, MIN_DELAY_SEC)
    ids = [p["id"] for p in profiles]
    return {"profiles": profiles, "current": data.get("current") if data.get("current") in ids else ids[0],
            "close_to_tray": data.get("close_to_tray", True),   # крестик прячет окно в трей
            "auto_update": data.get("auto_update", True),       # ставить новые версии без вопросов
            "tray_notify": data.get("tray_notify", False),      # уведомления Windows из трея (у них звук)
            "sound": data.get("sound", True),                   # свой тихий звук: новый пост ждёт решения
            "fast_unlocked": fast,                              # введён пароль: «Моментально» и паузы < 5 сек
            "show_advanced": data.get("show_advanced", False),  # раскрыты «Продвинутые настройки»
            # что включать в текстовый отчёт (ключи REPORT_FIELDS в app.py); None — всё
            "report_fields": data.get("report_fields"),
            # id профилей, работавших перед автообновлением, — их и запустить после него
            "resume_profiles": data.get("resume_profiles", [])}


def normalize_profile(p: dict) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(p)
    cfg["channels"] = channels(cfg)
    cfg.pop("channel", None)
    return cfg


def new_profile(config: dict, base: dict, name: str) -> dict:
    """Новый профиль — копия настроек base, но со своей сессией, промптом и списком сделанного."""
    # Случайный id: у удалённого профиля и нового не совпадут файлы (сделанные посты, промпт)
    pid = secrets.token_hex(3)
    p = dict(base, id=pid, name=name, enabled=True,
             session_name=f"account_{pid}", prompt_file=f"prompt_{pid}.txt")
    if prompt_path(base).exists():
        prompt_path(p).write_text(prompt_path(base).read_text(encoding="utf-8"), encoding="utf-8")
    config["profiles"].append(p)
    return p


def done_file(cfg) -> Path:
    return BASE / f"done_posts_{cfg['id']}.txt"


def session_files(cfg) -> list[Path]:
    """Файл сессии Telegram профиля (полный доступ к аккаунту) и его журнал SQLite."""
    s = BASE / f"{cfg['session_name']}.session"
    return [s, s.with_name(s.name + "-journal")]


def channels(cfg) -> list[str]:
    """Список каналов; старый конфиг с одним "channel" тоже понимаем."""
    chans = cfg.get("channels") or ([cfg["channel"]] if cfg.get("channel") else [])
    return list(dict.fromkeys(c for c in (normalize_channel(c) for c in chans) if c))


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_channel(s: str) -> str:
    """Канал из списка в одном виде:
    публичный — 'name' (из '@name', 't.me/name', 't.me/name/123');
    закрытый — 't.me/c/<id>' (из ссылки на его пост или id -100…) или 't.me/+<hash>' (ссылка-приглашение)."""
    s = s.strip()
    m = re.search(r"(?:t\.me|telegram\.me)/(?:joinchat/|\+)([A-Za-z0-9_-]+)", s)
    if m:
        return f"t.me/+{m.group(1)}"
    m = re.search(r"(?:t\.me|telegram\.me)/(?:s/)?c/(\d+)", s)
    if m:
        return f"t.me/c/{m.group(1)}"
    m = re.fullmatch(r"-100(\d+)", s)
    if m:
        return f"t.me/c/{m.group(1)}"
    m = re.search(r"(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]+)", s)
    if m:
        return m.group(1)
    return s.lstrip("@")


def channel_label(c: str) -> str:
    """Как показать канал из списка: '@name' у публичного, ссылка — у закрытого."""
    return c if c.startswith("t.me/") else "@" + c


def parse_post_link(s: str) -> tuple[str | int, int]:
    """Ссылка на пост → (канал, номер поста). Канал — username или id закрытого канала (-100…).
    Понимает t.me/канал/123, t.me/s/канал/123, t.me/c/<id>/123, посты в темах, tg://resolve и tg://privatepost."""
    from urllib.parse import parse_qs, urlsplit
    s = s.strip()
    if s.startswith("tg://"):
        u = urlsplit(s)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.netloc == "resolve" and q.get("domain") and q.get("post", "").isdigit():
            return q["domain"], int(q["post"])
        if u.netloc == "privatepost" and q.get("channel", "").isdigit() and q.get("post", "").isdigit():
            return int("-100" + q["channel"]), int(q["post"])
        raise ValueError("В ссылке tg:// нет канала или номера поста")
    m = re.search(r"(?:t\.me|telegram\.me|telegram\.dog)/(\S+)", s)
    if not m:
        raise ValueError("Это не ссылка на пост Telegram — нужна вида t.me/канал/123")
    path = [p for p in urlsplit("https://x/" + m.group(1)).path.split("/") if p]
    if path and path[0] == "s":
        path = path[1:]
    # Последнее число — сам пост; между ними может быть номер темы (t.me/канал/тема/пост)
    if len(path) >= 3 and path[0] == "c" and path[1].isdigit() and path[-1].isdigit():
        return int("-100" + path[1]), int(path[-1])
    if len(path) >= 2 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", path[0]) and path[-1].isdigit():
        return path[0], int(path[-1])
    raise ValueError("В ссылке нет номера поста — нужна ссылка на конкретный пост: t.me/канал/123 "
                     "(в Telegram: правой кнопкой по посту → «Копировать ссылку»)")


def prompt_path(cfg) -> Path:
    return BASE / cfg["prompt_file"]


def images_path(cfg) -> Path:
    p = Path(cfg["images_dir"])
    return p if p.is_absolute() else BASE / p


def list_images(cfg) -> list[Path]:
    folder = images_path(cfg)
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir()
                  if p.is_file() and p.suffix.lower() in IMAGE_EXT)


# Сюда ставит официальный установщик; PATH у уже запущенной программы об этом не знает
NATIVE_CLAUDE = Path.home() / ".local" / "bin" / "claude.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def find_claude() -> str | None:
    # На Windows предпочитаем настоящий .exe, а не обёртку .cmd
    found = shutil.which("claude.exe") or shutil.which("claude")
    if found:
        return found
    return str(NATIVE_CLAUDE) if NATIVE_CLAUDE.exists() else None


def claude_status() -> dict:
    """{'installed', 'loggedIn', 'email', 'authMethod', 'subscriptionType'}"""
    exe = find_claude()
    if not exe:
        return {"installed": False, "loggedIn": False}
    try:
        r = subprocess.run([exe, "auth", "status", "--json"], capture_output=True,
                           timeout=30, env=cli_env(), creationflags=NO_WINDOW)
        info = json.loads(decode_any(r.stdout))
    except Exception:
        info = {"loggedIn": False}
    info["installed"] = True
    return info


def api_key(cfg) -> str | None:
    return str(cfg.get("api_key", "")).strip() or os.environ.get("ANTHROPIC_API_KEY")


def check_api_key(cfg) -> tuple[bool, str]:
    """Проверка ключа без траты токенов: запрашиваем описание выбранной модели."""
    import anthropic
    key = api_key(cfg)
    if not key:
        return False, "Ключ не указан"
    try:
        m = anthropic.Anthropic(api_key=key, timeout=20, max_retries=1).models.retrieve(
            cfg.get("api_model", API_MODELS[0]))
        return True, f"Ключ работает ✓  модель {m.display_name} доступна"
    except anthropic.AuthenticationError:
        return False, "Ключ не подходит"
    except anthropic.NotFoundError:
        return False, "Ключ работает, но модель недоступна для этого аккаунта"
    except anthropic.APIConnectionError:
        return False, "Нет связи с API — проверьте интернет"
    except anthropic.APIStatusError as e:
        return False, f"Ошибка API ({e.status_code}): {e.message}"


def install_claude() -> tuple[bool, str]:
    """Официальный установщик Claude Code для Windows (Node.js не нужен)."""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         "irm https://claude.ai/install.ps1 | iex"],
        capture_output=True, timeout=600, env=cli_env(), creationflags=NO_WINDOW)
    out = (decode_any(r.stdout) + "\n" + decode_any(r.stderr)).strip()
    return find_claude() is not None, out


def open_claude_login():
    """Открывает вход в отдельном окне консоли: там ссылка/браузер и, если нужно, поле для кода."""
    subprocess.Popen([find_claude(), "auth", "login", "--claudeai"],
                     env=cli_env(), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def _builtin_telegram_app() -> tuple[int, str] | None:
    """Встроенное приложение Telegram. Модуль _builtin_api.py создаёт build.py из секретов
    сборки; в репозитории его нет. Значения в нём замаскированы — только от поиска строк в .exe."""
    try:
        from _builtin_api import BLOB, MASK
        api_id, api_hash = bytes(b ^ MASK[i % len(MASK)] for i, b in enumerate(BLOB)).decode().split(":")
        return int(api_id), api_hash
    except Exception:
        return None


BUILTIN_TELEGRAM_APP = _builtin_telegram_app()


def telegram_app(cfg) -> tuple[int, str] | None:
    """(api_id, api_hash) для подключения: свои из настроек, если указаны, иначе встроенные."""
    own_id, own_hash = str(cfg.get("api_id", "")).strip(), str(cfg.get("api_hash", "")).strip()
    if own_id or own_hash:
        return (int(own_id), own_hash) if own_id.isdigit() and own_hash else None
    return BUILTIN_TELEGRAM_APP


# Telegram не принял ключ приложения: неверный или заблокирован (ключ попал в открытый доступ)
API_KEY_ERRORS = (errors.ApiIdInvalidError, errors.ApiIdPublishedFloodError)


def api_key_error(cfg) -> str:
    """Понятное объяснение, когда Telegram отверг API ID / API Hash, — свои или встроенные."""
    if str(cfg.get("api_id", "")).strip() or str(cfg.get("api_hash", "")).strip():
        return ("Telegram не принял ваши API ID и API Hash — проверьте их в «Настройках»"
                + (" или очистите оба поля, чтобы работать со встроенным ключом" if BUILTIN_TELEGRAM_APP else ""))
    return ("Telegram не принял встроенный ключ программы. Обновите программу («Настройки» → «Программа» → "
            "«Проверить обновления») или укажите свои API ID и API Hash с my.telegram.org")


JOIN_PAUSE = 2   # сек между вступлениями в каналы из списка
MUTE_FOREVER = 2 ** 31 - 1   # «выключить уведомления навсегда» в Telegram


def wait_text(seconds: int) -> str:
    """40 → «40 с», 125 → «3 мин», 7500 → «2 ч 5 мин» (минуты округляем вверх)."""
    seconds = max(int(seconds or 0), 0)
    if seconds < 60:
        return f"{seconds} с"
    minutes = -(-seconds // 60)
    if minutes < 60:
        return f"{minutes} мин"
    h, m = divmod(minutes, 60)
    return f"{h} ч {m} мин" if m else f"{h} ч"


def flood_wait_error(e) -> str:
    return f"Слишком много попыток — Telegram просит подождать {wait_text(e.seconds)} и попробовать снова"


def validate(cfg) -> list[str]:
    """Список понятных проблем, мешающих запуску."""
    problems = []
    if not telegram_app(cfg):
        own_id, own_hash = str(cfg.get("api_id", "")).strip(), str(cfg.get("api_hash", "")).strip()
        if own_id or own_hash:
            problems.append("Укажите и API ID (число), и API Hash — или очистите оба поля, "
                            "чтобы работать со встроенным ключом" if BUILTIN_TELEGRAM_APP else
                            "Укажите и API ID (число), и API Hash с my.telegram.org")
        else:
            problems.append("Не указаны API ID и API Hash (с my.telegram.org)")
    if not channels(cfg):
        problems.append("Не указан ни один канал")
    backend = cfg.get("backend")
    if backend == "pastes":
        if not cfg.get("pastes"):
            problems.append("Выбран режим без нейросети, но список паст пуст — «Настройки» → «Нейросеть»")
    elif (cfg.get("publish_mode") == "instant" and not cfg.get("confirm_before_post", True)
            and not cfg.get("instant_comments")):
        problems.append("Выбрана моментальная публикация, но нет заготовок — "
                        "«Настройки» → «Автоматический режим»")
    if cfg.get("proxy_mode") == "custom" and not str(cfg.get("proxy", "")).strip():
        problems.append("Выбран свой прокси, но адрес не указан")
    try:
        telegram_proxy(cfg)
    except ValueError as e:
        problems.append(f"Прокси: {e}")
    if backend == "pastes":   # промпт и нейросеть не нужны
        return problems
    p = prompt_path(cfg)
    if not p.exists() or not p.read_text(encoding="utf-8").strip():
        problems.append("Промпт пустой — заполните вкладку «Промпт»")
    if backend == "api":
        if not api_key(cfg):
            problems.append("Не указан API-ключ Anthropic — «Настройки» → «Нейросеть»")
        return problems
    if backend == "gemini_api":
        if not gemini_key(cfg):
            problems.append("Не указан API-ключ Gemini — «Настройки» → «Нейросеть»")
        return problems
    if backend == "openai_api":
        if not openai_key(cfg):
            problems.append("Не указан API-ключ OpenAI — «Настройки» → «Нейросеть»")
        return problems
    if backend == "zai":
        if not zai_key(cfg):
            problems.append("Не указан ключ Z.ai — «Настройки» → «Нейросеть» → «Получить бесплатный ключ»")
        return problems
    if backend == "openai_compat":
        if not str(cfg.get("compat_base_url", "")).strip():
            problems.append("Не указан адрес сервера своей модели — «Настройки» → «Нейросеть»")
        if not str(cfg.get("compat_model", "")).strip():
            problems.append("Не выбрана модель — «Настройки» → «Нейросеть» → «Проверить подключение»")
        return problems
    if backend == "codex":
        st = codex_status()
        if not st["installed"]:
            problems.append("Не установлен Codex CLI — «Настройки» → «Установить и войти»")
        elif not st["loggedIn"]:
            problems.append("Не выполнен вход в ChatGPT — «Настройки» → «Войти в ChatGPT»")
        return problems
    if backend == "gemini_cli":
        st = agy_status()
        if not st["installed"]:
            problems.append("Не установлен Antigravity CLI — «Настройки» → «Установить и войти»")
        elif not st["loggedIn"]:
            problems.append("Не выполнен вход в Google для Antigravity — «Настройки» → «Войти в Google»")
        return problems
    st = claude_status()
    if not st["installed"]:
        problems.append("Не установлен Claude Code — «Настройки» → «Установить и войти»")
    elif not st.get("loggedIn"):
        problems.append("Не выполнен вход в Claude — «Настройки» → «Войти в Claude»")
    return problems


# ---------- прокси ----------
# Где Telegram и нейросети заблокированы, нужен VPN. В режиме TUN он программе не мешает,
# а в режиме «системный прокси» его надо передать явно: Telethon и CLI нейросетей
# настройки прокси Windows сами не читают (Python-SDK API читают — через httpx).

def system_proxy() -> str | None:
    """Прокси из переменных окружения или настроек Windows (его выставляет VPN-клиент)."""
    from urllib.request import getproxies
    p = getproxies()
    return p.get("https") or p.get("http") or p.get("socks") or p.get("all")


def parse_proxy(s: str) -> dict:
    """'socks5://user:pass@host:port', 'http://host:port', 'host:port' (= http)
    или ссылка MTProxy t.me/proxy?server=…&port=…&secret=… . Ошибка — ValueError с понятным текстом."""
    from urllib.parse import parse_qs, unquote, urlsplit
    s = s.strip()
    if "proxy?" in s:
        q = {k: v[0] for k, v in parse_qs(urlsplit(s).query).items()}
        try:
            host, port, secret = q["server"], int(q["port"]), q["secret"]
        except (KeyError, ValueError):
            raise ValueError("В ссылке MTProxy нет server, port или secret")
        try:
            raw = bytes.fromhex(secret)
        except ValueError:
            raw = base64.urlsafe_b64decode(secret + "=" * (-len(secret) % 4))
        if raw[:1] == b"\xee":
            raise ValueError("MTProxy с секретом ee… (FakeTLS) не поддерживается — "
                             "нужен прокси с секретом dd… или SOCKS5/HTTP")
        return {"type": "mtproxy", "host": host, "port": port, "secret": raw.hex()}
    u = urlsplit(s if "://" in s else "http://" + s)
    kind = {"socks": "socks5", "socks5h": "socks5", "https": "http"}.get(u.scheme.lower(), u.scheme.lower())
    if kind not in ("socks5", "socks4", "http"):
        raise ValueError(f"Неизвестный тип прокси «{u.scheme}» — нужен socks5://, http:// или ссылка MTProxy")
    try:
        port = u.port
    except ValueError:
        port = None
    if not u.hostname or not port:
        raise ValueError("В адресе прокси нет хоста или порта (пример: socks5://127.0.0.1:10808)")
    return {"type": kind, "host": u.hostname, "port": port,
            "user": unquote(u.username) if u.username else None,
            "password": unquote(u.password) if u.password else None}


def telegram_proxy(cfg) -> dict | None:
    """Прокси для Telegram по настройке профиля; None — подключаемся напрямую."""
    mode = cfg.get("proxy_mode", "system")
    if mode == "none":
        return None
    s = str(cfg.get("proxy", "")).strip() if mode == "custom" else system_proxy()
    return parse_proxy(s) if s else None


def proxy_label(p: dict | None) -> str:
    """Адрес прокси для журнала — без логина и пароля."""
    return f"{p['type']}://{p['host']}:{p['port']}" if p else "напрямую"


def cli_env(drop=()) -> dict:
    """Окружение для CLI нейросетей и установщиков: системный HTTP-прокси передаём переменными."""
    env = {k: v for k, v in os.environ.items() if k not in drop}
    if not any(k.upper() == "HTTPS_PROXY" for k in env):
        p = system_proxy()
        if p and p.startswith("http"):
            env["HTTPS_PROXY"] = env["HTTP_PROXY"] = p
            env.setdefault("NO_PROXY", "localhost,127.0.0.1,::1")   # вход через браузер идёт на localhost
    return env


# ---------- автозапуск с Windows ----------
# Запись в HKCU\…\Run: только для текущего пользователя, прав администратора не нужно.

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "TG Autocomment"
AUTOSTART_ARG = "--autostart"    # с ним окно стартует в трее и через AUTO_RUN_DELAY сек начинает работу
AUTO_RUN_DELAY = 30              # время на подключение VPN и сети после входа в Windows


def autostart_command() -> str:
    if FROZEN:
        return f'"{sys.executable}" {AUTOSTART_ARG}'
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")   # без чёрного окна консоли
    return f'"{pyw if pyw.exists() else exe}" "{Path(__file__).parent / "app.py"}" {AUTOSTART_ARG}'


def get_autostart() -> str | None:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, RUN_NAME)[0]
    except OSError:
        return None


def set_autostart(on: bool):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


BACKEND_NAMES = {"claude_code": "Claude Code", "api": "Claude API", "gemini_cli": "Antigravity",
                 "gemini_api": "Gemini API", "codex": "Codex", "openai_api": "OpenAI API",
                 "zai": "Z.ai", "openai_compat": "Своя модель", "pastes": "Пасты"}

# Так сервисы отвечают на запрос из страны, где они не работают
REGION_MARKERS = ("not currently available in your location", "location is not supported",
                  "unsupported_country", "unsupported country", "not available in your country",
                  "region, or territory not supported", "request not allowed")


def explain_ai_error(name: str, msg: str) -> str:
    """Текст ошибки нейросети для журнала и очереди; отказ по стране — с подсказкой про VPN."""
    msg = msg.removeprefix(f"{name}: ").strip()
    text = msg if msg.startswith(f"Ошибка {name}") else f"Ошибка {name}: {msg}"
    if any(m in msg.lower() for m in REGION_MARKERS):
        sp = system_proxy()
        route = f"через системный прокси {sp}" if sp else "без системного прокси (через VPN в режиме TUN или напрямую)"
        text += (f"\n{name} недоступен из страны, откуда пришёл запрос. Включите VPN с сервером там, где сервис "
                 f"работает (например, США или Европа) — в режиме TUN или «системный прокси» — и повторите. "
                 f"Сейчас запросы идут {route}. Не помогает — попробуйте другой сервер VPN или другой "
                 "способ подключения в «Настройках». Без VPN работает «Z.ai (бесплатно)».")
    return text


def decode_any(data: bytes) -> str:
    """Windows-консоль может отдавать ошибки в cp866/cp1251 — пробуем все."""
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


# ---------- Antigravity CLI (Google, преемник Gemini CLI) ----------
# С 18.06.2026 Gemini CLI не обслуживает личные Google-аккаунты — вместо него agy.

AGY_DEFAULT = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
AGY_AGENT = "autocomment"


def find_agy() -> str | None:
    found = shutil.which("agy.exe") or shutil.which("agy")
    if found:
        return found
    return str(AGY_DEFAULT) if AGY_DEFAULT.exists() else None


def agy_status() -> dict:
    """`agy models` без входа сразу отвечает «Please sign in», после входа — списком моделей."""
    exe = find_agy()
    if not exe:
        return {"installed": False, "loggedIn": False}
    try:
        r = subprocess.run([exe, "models"], capture_output=True, timeout=40,
                           stdin=subprocess.DEVNULL, env=cli_env(), creationflags=NO_WINDOW)
        out = decode_any(r.stdout) + decode_any(r.stderr)
    except subprocess.TimeoutExpired:
        return {"installed": True, "loggedIn": False}
    if "sign in" in out.lower() or "authentication required" in out.lower():
        return {"installed": True, "loggedIn": False}
    # Строки вида «gemini-3.8-flash-medium<TAB>Gemini 3.8 Flash (Medium)»; есть и Claude, и GPT
    models = [line.split("\t")[0].strip() for line in out.splitlines() if "\t" in line]
    return {"installed": True, "loggedIn": r.returncode == 0, "models": list(dict.fromkeys(models))}


def install_agy() -> tuple[bool, str]:
    """Официальный установщик Antigravity CLI для Windows."""
    r = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         "irm https://antigravity.google/cli/install.ps1 | iex"],
        capture_output=True, timeout=600, env=cli_env(), creationflags=NO_WINDOW)
    out = (decode_any(r.stdout) + "\n" + decode_any(r.stderr)).strip()
    return find_agy() is not None, out


def open_agy_login():
    """Первый запуск agy без аргументов открывает браузер для входа в Google-аккаунт."""
    subprocess.Popen([find_agy()], cwd=str(Path.home()),
                     env=cli_env(), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


# ---------- Gemini API ----------

def gemini_key(cfg) -> str | None:
    return (str(cfg.get("gemini_api_key", "")).strip()
            or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))


def check_gemini_key(cfg) -> tuple[bool, str, list[str]]:
    """Проверка ключа без траты токенов: получаем список доступных моделей."""
    from google import genai
    from google.genai import errors as gerr
    key = gemini_key(cfg)
    if not key:
        return False, "Ключ не указан", []
    try:
        client = genai.Client(api_key=key)
        models = sorted(m.name.removeprefix("models/") for m in client.models.list()
                        if "generateContent" in (m.supported_actions or []) and "gemini" in m.name)
    except gerr.APIError as e:
        if e.code in (400, 401, 403):
            return False, "Ключ не подходит", []
        return False, f"Ошибка API ({e.code}): {e.message}", []
    except Exception as e:
        return False, f"Нет связи с Gemini API: {e}", []
    model = cfg.get("gemini_api_model") or GEMINI_API_DEFAULT
    if model not in models:
        return True, f"Ключ работает ✓, но модели {model} нет — выберите из списка", models
    return True, f"Ключ работает ✓  доступно моделей: {len(models)}", models


# ---------- ChatGPT: Codex CLI по подписке и OpenAI API по ключу ----------

NPM_GLOBAL = Path(os.environ.get("APPDATA", "")) / "npm"
NODE_DEFAULT = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "nodejs"
CODEX_DIR = Path.home() / ".codex"
# Лишние для комментариев возможности Codex: меньше служебного текста — меньше расход лимита
CODEX_FEATURES_OFF = ["apps", "plugins", "multi_agent", "image_generation", "browser_use",
                      "computer_use", "goals", "shell_tool", "unified_exec"]
OPENAI_API_DEFAULT = "gpt-5.5"


def find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    exe = NODE_DEFAULT / "node.exe"
    return str(exe) if exe.exists() else None


def find_codex() -> str | None:
    """Запускаем сам codex.exe из npm-пакета, минуя codex.cmd: cmd.exe портит кириллицу в аргументах."""
    roots = [NPM_GLOBAL / "node_modules" / "@openai"]
    if shutil.which("codex"):
        roots.append(Path(shutil.which("codex")).parent / "node_modules" / "@openai")
    for root in roots:
        for pattern in ("codex/node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe",
                        "codex-win32-*/vendor/*/bin/codex.exe"):
            found = sorted(root.glob(pattern))
            if found:
                return str(found[0])
    return None


def _codex_account() -> dict:
    """Почта и тариф из id_token в ~/.codex/auth.json (сам токен никуда не передаём)."""
    try:
        auth = json.loads((CODEX_DIR / "auth.json").read_text(encoding="utf-8"))
        payload = auth["tokens"]["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        plan = claims.get("https://api.openai.com/auth", {}).get("chatgpt_plan_type", "")
        return {"email": claims.get("email", ""), "plan": plan}
    except Exception:
        return {}


def codex_status() -> dict:
    exe = find_codex()
    if not exe:
        return {"installed": False, "loggedIn": False}
    try:
        r = subprocess.run([exe, "login", "status"], capture_output=True, timeout=30,
                           stdin=subprocess.DEVNULL, env=cli_env(), creationflags=NO_WINDOW)
        out = (decode_any(r.stdout) + decode_any(r.stderr)).lower()
    except Exception:
        return {"installed": True, "loggedIn": False}
    if r.returncode != 0 or "not logged in" in out:
        return {"installed": True, "loggedIn": False}
    st = {"installed": True, "loggedIn": True,
          "authMethod": "chatgpt" if "chatgpt" in out else "api", **_codex_account()}
    try:   # модели, доступные этому аккаунту
        r = subprocess.run([exe, "debug", "models"], capture_output=True, timeout=30,
                           stdin=subprocess.DEVNULL, env=cli_env(), creationflags=NO_WINDOW)
        data = json.loads(decode_any(r.stdout))
        st["models"] = [m["slug"] for m in data.get("models", data)
                        if m.get("visibility") == "list" and "image" in (m.get("input_modalities") or [])]
    except Exception:
        pass
    return st


def install_codex() -> tuple[bool, str]:
    """Node.js (если нет) через winget, затем Codex CLI через npm."""
    out = ""
    if not find_node():
        r = subprocess.run(["winget", "install", "-e", "--id", "OpenJS.NodeJS.LTS", "--silent",
                            "--accept-package-agreements", "--accept-source-agreements"],
                           capture_output=True, timeout=900, env=cli_env(), creationflags=NO_WINDOW)
        out += decode_any(r.stdout) + decode_any(r.stderr)
        if not find_node():
            return False, out + "\nНе удалось установить Node.js"
    npm = Path(find_node()).parent / "npm.cmd"
    r = subprocess.run([str(npm), "install", "-g", "@openai/codex"], capture_output=True,
                       timeout=900, env=cli_env(), creationflags=NO_WINDOW)
    out += decode_any(r.stdout) + decode_any(r.stderr)
    return find_codex() is not None, out.strip()


def open_codex_login():
    """Вход через аккаунт ChatGPT. Если уже вошли — сначала выходим, чтобы сменить аккаунт."""
    exe = find_codex()
    if codex_status().get("loggedIn"):
        subprocess.run([exe, "logout"], capture_output=True, timeout=30, env=cli_env(), creationflags=NO_WINDOW)
    subprocess.Popen([exe, "login"], cwd=str(Path.home()),
                     env=cli_env(), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


def openai_key(cfg) -> str | None:
    return str(cfg.get("openai_api_key", "")).strip() or os.environ.get("OPENAI_API_KEY")


def check_openai_key(cfg) -> tuple[bool, str, list[str]]:
    """Проверка ключа без траты токенов: получаем список доступных моделей."""
    import openai
    key = openai_key(cfg)
    if not key:
        return False, "Ключ не указан", []
    try:
        client = openai.OpenAI(api_key=key, timeout=20, max_retries=1)
        models = sorted(m.id for m in client.models.list()
                        if m.id.startswith(("gpt-", "o")) and not any(
                            x in m.id for x in ("audio", "realtime", "tts", "transcribe", "image", "embedding", "search")))
    except openai.AuthenticationError:
        return False, "Ключ не подходит", []
    except openai.APIConnectionError:
        return False, "Нет связи с OpenAI API — проверьте интернет", []
    except openai.APIStatusError as e:
        return False, f"Ошибка API ({e.status_code}): {e.message}", []
    model = cfg.get("openai_api_model") or OPENAI_API_DEFAULT
    if model not in models:
        return True, f"Ключ работает ✓, но модели {model} нет — выберите из списка", models
    return True, f"Ключ работает ✓  доступно моделей: {len(models)}", models


# ---------- своя модель: любой OpenAI-совместимый сервер ----------
# LM Studio, Ollama, llama.cpp, vLLM — локально; OpenRouter, DeepSeek и т. п. — в облаке.
# Запросы — классическим chat/completions: его понимают все такие серверы.

COMPAT_PRESETS = {"LM Studio": "http://localhost:1234/v1", "Ollama": "http://localhost:11434/v1"}


def is_local_url(url: str) -> bool:
    """Сервер на этом компьютере или в домашней сети — к нему ходим мимо системного прокси (VPN)."""
    import ipaddress
    from urllib.parse import urlsplit
    host = (urlsplit(url).hostname or "").lower()
    if host in ("localhost", "") or host.endswith((".local", ".lan")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def compat_client(cfg, asynchronous=False):
    import httpx
    import openai
    url = str(cfg.get("compat_base_url", "")).strip().rstrip("/")
    key = str(cfg.get("compat_api_key", "")).strip() or "not-needed"   # локальным серверам ключ не нужен
    local = is_local_url(url)
    if asynchronous:
        http = httpx.AsyncClient(trust_env=False) if local else None
        return openai.AsyncOpenAI(base_url=url, api_key=key, http_client=http, max_retries=1)
    http = httpx.Client(trust_env=False) if local else None
    return openai.OpenAI(base_url=url, api_key=key, http_client=http, timeout=20, max_retries=0)


def chat_content(user_msg: str, images: list[Path]) -> str | list:
    """Сообщение для chat/completions: текст, а с картинками — текст и картинки в data:-URL."""
    if not images:
        return user_msg
    content = [{"type": "text", "text": user_msg + "\n\nК посту приложены картинки — учти, что на них. "
                                                   "Выведи только сам комментарий."}]
    for img in images:
        mime = mimetypes.guess_type(img.name)[0] or "image/jpeg"
        content.append({"type": "image_url", "image_url": {
            "url": f"data:{mime};base64,{base64.b64encode(img.read_bytes()).decode()}"}})
    return content


def compat_connection_hint(url: str) -> str:
    if is_local_url(url):
        return (f"Нет связи с {url} — запущен ли сервер? LM Studio: вкладка Developer → Start Server; "
                "Ollama: программа должна быть запущена")
    return f"Нет связи с {url} — проверьте адрес и интернет (или VPN)"


def check_compat(cfg) -> tuple[bool, str, list[str]]:
    """Проверка подключения без генерации: запрашиваем список моделей сервера."""
    import openai
    url = str(cfg.get("compat_base_url", "")).strip()
    if not url:
        return False, "Адрес сервера не указан", []
    try:
        with compat_client(cfg) as client:
            models = sorted(m.id for m in client.models.list())
    except openai.APIConnectionError:
        return False, compat_connection_hint(url), []
    except openai.AuthenticationError:
        return False, "Сервер требует API-ключ (или ключ не подходит)", []
    except openai.NotFoundError:
        return False, "По этому адресу нет OpenAI-совместимого API — адрес обычно оканчивается на /v1", []
    except openai.APIStatusError as e:
        return False, f"Ошибка сервера ({e.status_code}): {e.message}", []
    except Exception as e:
        return False, f"Не удалось подключиться: {e}", []
    if not models:
        return True, "Сервер работает ✓, но моделей нет — загрузите модель (в LM Studio — «Load model»)", []
    model = str(cfg.get("compat_model", "")).strip()
    if model and model not in models:
        return True, f"Сервер работает ✓, но модели {model} нет — выберите из списка", models
    return True, f"Сервер работает ✓  моделей: {len(models)}", models


# ---------- Z.ai (GLM): бесплатные модели, работает из России без VPN и без карты ----------
# API OpenAI-совместимый. Бесплатные модели отвечают по одному запросу за раз на ключ.

ZAI_URL = "https://api.z.ai/api/paas/v4"
ZAI_KEYS_URL = "https://z.ai/manage-apikey/apikey-list"
ZAI_MODELS = ["glm-4.7-flash", "glm-4.5-flash"]   # бесплатные текстовые — по порядку предпочтения
ZAI_VISION_MODEL = "glm-4.6v-flash"              # бесплатная, видит картинки поста
ZAI_KEY_RE = re.compile(r"^[0-9A-Za-z]{24,64}\.[0-9A-Za-z]{8,32}$")   # так выглядит ключ: «a1b2…f9.XyZ…»
ZAI_RETRY_DELAYS = (5, 15, 30)   # паузы перед повтором, когда Z.ai занят или сбоит
ZAI_CHECK_WAIT = 120             # сколько проверка ключа ждёт, пока аккаунты допишут свои запросы, сек
_zai_locks: dict[str, threading.Lock] = {}   # по ключу: профили работают каждый в своём потоке
_zai_locks_guard = threading.Lock()
_zai_gone: set[str] = set()          # модели, которые Z.ai перестал узнавать (код 1211) — дальше их пропускаем
_zai_no_thinking: set[str] = set()   # модели, которые не приняли параметр thinking — шлём без него


def zai_key(cfg) -> str | None:
    return str(cfg.get("zai_api_key", "")).strip() or os.environ.get("ZAI_API_KEY")


def zai_lock(key: str) -> threading.Lock:
    with _zai_locks_guard:
        return _zai_locks.setdefault(key, threading.Lock())


def zai_client(key: str, asynchronous=False):
    import openai
    if asynchronous:
        return openai.AsyncOpenAI(base_url=ZAI_URL, api_key=key, max_retries=0)   # повторы — свои, с паузами
    return openai.OpenAI(base_url=ZAI_URL, api_key=key, timeout=30, max_retries=0)


def zai_extra(model: str) -> dict | None:
    """Для комментария думать незачем — без «размышлений» быстрее. Не принявшим параметр — не шлём."""
    return None if model in _zai_no_thinking else {"thinking": {"type": "disabled"}}


def zai_thinking_rejected(model: str, status: int, msg: str) -> bool:
    """Модель не приняла thinking — запоминаем, чтобы повторить без него. True — стоит повторить."""
    if status == 400 and "thinking" in msg.lower() and model not in _zai_no_thinking:
        _zai_no_thinking.add(model)
        return True
    return False


def zai_error(e) -> tuple[str, str]:
    """Код и текст ошибки Z.ai: {"error": {"code": "1302", "message": "…"}}."""
    body = getattr(e, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if not isinstance(body, dict):
        body = {}
    return str(body.get("code", "")), str(body.get("message") or getattr(e, "message", "") or e)


ZAI_BAD_KEY = "Ключ Z.ai не подходит — скопируйте его заново на z.ai («Получить бесплатный ключ»)"
ZAI_BUSY_CODES = {"1302", "1305", "1313"}            # «слишком часто» и «перегружен» — подождать и повторить
ZAI_LIMIT_CODES = {"1308", "1310", "1316", "1317"}   # исчерпан лимит за период — повтор не поможет


def zai_busy(status: int, code: str) -> bool:
    """Временная занятость или сбой Z.ai — стоит подождать и повторить."""
    return code in ZAI_BUSY_CODES or status >= 500 or (status == 429 and not code)


def zai_error_text(status: int, code: str, msg: str, model: str) -> str:
    if code in ZAI_LIMIT_CODES:
        return f"Исчерпан бесплатный лимит Z.ai — {msg}"
    choose = (f"выберите бесплатную {ZAI_MODELS[0]} в «Настройках»" if model not in ZAI_MODELS
              else "похоже, бесплатной она больше не является — выберите другую модель в «Настройках»")
    if code == "1113":
        return f"Z.ai просит пополнить баланс для модели {model} — {choose}"
    if code == "1311":
        return f"Модель {model} не входит в ваш тариф Z.ai — {choose}"
    if code == "1211":
        return f"Z.ai не знает модель {model} — выберите другую в «Настройках»"
    if code == "1301":
        return "Z.ai отказался отвечать: посчитал пост или промпт недопустимым"
    return f"Ошибка Z.ai ({status}): {msg}"


def zai_models_order(model: str) -> list[str]:
    """Выбранная модель, за ней остальные бесплатные — на случай, если Z.ai какую-то отключил."""
    return [m for m in dict.fromkeys([model, *ZAI_MODELS]) if m not in _zai_gone] or [model]


def check_zai_key(cfg) -> tuple[bool, str, list[str]]:
    """Проверка ключа крошечным запросом к модели — для бесплатной ничего не стоит.
    Возвращает список моделей, первой — рабочую (её и выберет окно)."""
    import openai
    key = zai_key(cfg)
    if not key:
        return False, "Ключ не указан", []
    model = str(cfg.get("zai_model", "")).strip() or ZAI_MODELS[0]
    models = zai_models_order(model)
    lock = zai_lock(key)   # бесплатно — по одному запросу на ключ: не мешаем работающим аккаунтам
    if not lock.acquire(timeout=ZAI_CHECK_WAIT):
        return False, "Z.ai занят запросами аккаунтов — проверьте ключ чуть позже", []
    try:
        with zai_client(key) as client:
            while True:
                try:
                    client.chat.completions.create(
                        model=models[0], max_tokens=1, messages=[{"role": "user", "content": "Привет"}],
                        extra_body=zai_extra(models[0]))
                    break
                except openai.BadRequestError as e:
                    code, msg = zai_error(e)
                    if code == "1211" and len(models) > 1:
                        _zai_gone.add(models.pop(0))
                    elif not zai_thinking_rejected(models[0], e.status_code, msg):
                        raise
    except openai.AuthenticationError:
        return False, ZAI_BAD_KEY, []
    except openai.APIConnectionError:
        return False, "Нет связи с Z.ai — проверьте интернет", []
    except openai.APIStatusError as e:
        code, msg = zai_error(e)
        if code in ZAI_BUSY_CODES:   # до лимита дошли — значит, ключ рабочий
            return True, "Ключ работает ✓ (Z.ai сейчас занят) — нажмите «Сохранить»", models
        return False, zai_error_text(e.status_code, code, msg, models[0]), []
    finally:
        lock.release()
    if models[0] != model:
        return True, f"Ключ работает ✓, но модели {model} больше нет — выбрана {models[0]}. " \
                     "Нажмите «Сохранить»", models
    return True, "Ключ работает ✓ — нажмите «Сохранить»", models


VARIANTS_RE = re.compile(r"\{\{(.+?)\}\}", re.S)


def pick_variants(prompt: str) -> str:
    """{{вариант 1 | вариант 2 | …}} в промпте — к каждому запросу случайный вариант. Слабые модели
    из списка приёмов всегда берут один и тот же, а так комментарии получаются разными."""
    return VARIANTS_RE.sub(lambda m: random.choice(m.group(1).split("|")).strip(), prompt)


# Символы, которых нет на клавиатуре телефона, — сразу выдают нейросеть. Меняем на то, что напечатал бы человек.
HUMAN_TYPOGRAPHY = str.maketrans({"—": "-", "–": "-", "−": "-", "«": '"', "»": '"', "„": '"', "“": '"',
                                  "”": '"', "’": "'", "‘": "'", "…": "...", "×": "x",
                                  "\u00a0": " ", "\u202f": " ", "\u2009": " "})


def human_typography(text: str) -> str:
    """Длинные тире, ёлочки, многоточие одним знаком, × и неразрывные пробелы — в обычные символы;
    жирный markdown (**…**) Telegram показал бы звёздочками — убираем."""
    return text.translate(HUMAN_TYPOGRAPHY).replace("**", "") if text else text


def copies_post(text: str, post: str) -> bool:
    """Ответ — в основном куски поста дословно (от 20 символов подряд), а не свой комментарий.
    Считаем каждый символ ответа, попавший в такой кусок: модель бывает повторяет пост и дважды."""
    a, b = " ".join(text.lower().split()), " ".join(post.lower().split())
    n = 20
    if len(a) < 2 * n or not b:
        return False
    covered = bytearray(len(a))
    for i in range(len(a) - n + 1):
        if a[i:i + n] in b:
            covered[i:i + n] = b"\1" * n
    return sum(covered) > len(a) / 2


THINK_RE = re.compile(r"<think>.*?</think>", re.S | re.I)   # «размышления» DeepSeek-R1, Qwen3 и т. п.


def strip_reasoning(text: str) -> str:
    """Убирает «размышления» модели из ответа. Незакрытый <think> — ответ обрезан, публиковать нельзя."""
    text = THINK_RE.sub("", text)
    low = text.lower()
    if "</think>" in low:   # открывающий тег бывает в шаблоне модели, а в ответе только закрывающий
        text = text[low.rindex("</think>") + len("</think>"):]
    elif "<think>" in low:
        raise RuntimeError("Модель не закончила размышлять — ответ обрезан. Увеличьте лимит длины ответа "
                           "и контекст модели или возьмите модель без режима размышлений")
    return text.strip()


# ---------- пост, ожидающий решения ----------

@dataclass
class Pending:
    key: str                 # уникален в очереди: «чат:пост», у повторных ручных — «чат:пост#N»
    chat_id: int
    post_id: int
    post_text: str
    channel: str = ""        # @username или название канала
    profile: str = ""        # id профиля, от имени которого комментарий
    post_images: list[Path] = field(default_factory=list)
    comment: str = ""
    image: Path | None = None
    later_image: Path | None = None   # моментальный режим: картинка, которая придёт вместе с настоящим текстом
    media_ok: bool = True    # можно ли прикладывать картинку в группе обсуждения
    plain_ok: bool = True    # можно ли писать без картинки
    plain_forbidden: bool = False   # отправка без картинки получила отказ: в обсуждении так нельзя
    reply_peer: object = None   # группа обсуждения и id поста в ней — из проверки прав,
    reply_to: int = 0           # чтобы отправка не спрашивала их у Telegram ещё раз
    thread_at: float = 0.0      # когда их узнали (time.monotonic()) — давно, значит, перед отправкой спросить заново
    sent_chat: int = 0       # где и под каким id опубликован (группа обсуждения) —
    sent_id: int = 0         # нужен, чтобы заменить заготовку настоящим комментарием
    busy: bool = False       # идёт генерация/отправка
    publish_at: float = 0.0  # автопубликация по таймеру: когда (time.time()); 0 — ждёт решения человека
    user_timer: bool = False # таймер назначил человек («Опубликовать через…») — смена режима его не снимает
    error: str = ""
    source: str = ""         # откуда текст — для отчёта: имя нейросети, «паста», «заготовка»
    generated: str = ""      # текст, выданный программой: отличается от comment — значит, правили вручную

    @property
    def uid(self) -> str:
        """Ключ, уникальный среди всех профилей (один пост может ждать у нескольких аккаунтов)."""
        return f"{self.profile}|{self.key}"

    @property
    def post_key(self) -> str:
        """Сам пост — «чат:пост»: по нему помним, под какими постами уже есть комментарий."""
        return f"{self.chat_id}:{self.post_id}"


# ---------- отчёт об опубликованных комментариях ----------
# comments.jsonl — по строке на событие, файл только дописывается:
#   {"type": "sent", "id": "<чат>:<сообщение>", ...} — комментарий опубликован;
#   {"type": "edited", "id": …, "comment": …}       — заготовку заменили сгенерированным текстом;
#   {"type": "deleted", "id": …, "reason": …}       — заготовку удалили (нейросеть ответила SKIP).

_report_lock = threading.Lock()   # пишут движки всех профилей, каждый из своего потока
_report_gen = 0                   # растёт при каждой очистке — ReportReader тогда читает файл заново


def post_link(channel: str, chat_id: int, post_id: int, comment_id: int = 0) -> str:
    """Ссылка на пост (и на комментарий под ним) — открывается в Telegram."""
    if channel.startswith("@"):
        link = f"https://t.me/{channel[1:]}/{post_id}"
    else:   # закрытый канал: -100<id> → t.me/c/<id>
        link = f"https://t.me/c/{str(chat_id).removeprefix('-100')}/{post_id}"
    return link + (f"?comment={comment_id}" if comment_id else "")


def report_append(rec: dict):
    with _report_lock, REPORT_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def parse_report_line(line: str) -> dict | None:
    """Запись отчёта или None — если строка оборвана при сбое, поправлена руками или непонятна."""
    try:
        r = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(r, dict) or not isinstance(r.get("id"), str):
        return None
    kind = r.get("type")
    if kind == "sent":
        try:
            datetime.fromisoformat(r["time"])   # дальше время разбирается без проверок
        except (KeyError, TypeError, ValueError):
            return None
        r.setdefault("comment", "")
    elif kind == "edited":
        if not isinstance(r.get("comment"), str):
            return None
    elif kind != "deleted":
        return None
    return r


def _apply_report(recs: dict[str, dict], r: dict | None):
    """Учесть запись: новый комментарий — в recs, замена или удаление заготовки — в его запись."""
    if r is None:
        return
    if r["type"] == "sent":
        recs[r["id"]] = r
    elif (cur := recs.get(r["id"])) is not None:
        if r["type"] == "edited":
            cur["placeholder"] = cur["comment"]
            cur["comment"] = r["comment"]
            cur["source"] = r.get("source") or cur.get("source", "")
            if r.get("image"):   # картинка заготовки пришла вместе с настоящим текстом
                cur["image"] = r["image"]
        else:
            cur["deleted"] = r.get("reason") or "удалён"


class ReportReader:
    """Отчёт для окна: каждый load() разбирает только строки, дописанные с прошлого раза, —
    файл за месяцы работы большой, а обновляется после каждого комментария."""

    def __init__(self):
        self._recs: dict[str, dict] = {}
        self._pos = 0
        self._gen = -1

    def load(self) -> list[dict]:
        """Опубликованные комментарии (в порядке записи); замены и удаления заготовок учтены."""
        with _report_lock:
            if self._gen != _report_gen:   # отчёт очищали — читаем с начала
                self._recs, self._pos, self._gen = {}, 0, _report_gen
            try:
                with REPORT_FILE.open("rb") as f:
                    f.seek(self._pos)
                    data = f.read()
            except FileNotFoundError:
                data = b""
        end = data.rfind(b"\n") + 1   # недописанная последняя строка подождёт следующего раза
        self._pos += end
        for line in data[:end].decode("utf-8", "replace").splitlines():
            _apply_report(self._recs, parse_report_line(line))
        return list(self._recs.values())


def read_report() -> list[dict]:
    return ReportReader().load()


def clear_report(before: datetime | None = None) -> int:
    """Удаляет из отчёта комментарии, опубликованные раньше before (None — все). Возвращает их число.
    Битые строки при этом выбрасываются."""
    global _report_gen
    with _report_lock:
        if not REPORT_FILE.exists():
            return 0
        keep, kept_ids, removed = [], set(), 0
        for line in REPORT_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            r = parse_report_line(line)
            if r is None:
                continue
            if r["type"] == "sent":
                if before is None or datetime.fromisoformat(r["time"]) < before:
                    removed += 1
                    continue
                kept_ids.add(r["id"])
            elif r["id"] not in kept_ids:   # замена или удаление заготовки из удалённой записи
                continue
            keep.append(line)
        tmp = REPORT_FILE.with_suffix(".tmp")
        tmp.write_text("".join(x + "\n" for x in keep), encoding="utf-8")
        tmp.replace(REPORT_FILE)   # целиком или никак: сбой на середине не испортит отчёт
        _report_gen += 1
    return removed


# ---------- движок ----------

class ProfileLog(logging.LoggerAdapter):
    """Записи движка помечаются именем профиля, если профилей несколько."""

    def process(self, msg, kwargs):
        e = self.extra["engine"]
        return (f"[{e.cfg['name']}] {msg}" if e.show_name else msg), kwargs


class Engine:
    """
    Один профиль = один Engine: свой аккаунт Telegram, свой поток и своя очередь.
    Все публичные методы вызываются из потока окна и безопасны:
    работа уходит в asyncio-цикл фонового потока.
    События для окна кладутся в self.events:
      ("status", str)                  stopped / connecting / login / running
      ("login_needed", None)
      ("qr", url)                      новый QR для входа
      ("password_needed", None)        нужен облачный пароль 2FA
      ("login_error", text)
      ("code_sent", None)
      ("me", name)
      ("logged_out", ok)               вышли из аккаунта (ok=False — сеанс на сервере мог остаться)
      ("pending", Pending)             новый пост ждёт решения
      ("pending_update", Pending)
      ("pending_done", (key, result))  published / skipped
      ("posted", None)                 счётчик опубликованных
      ("report", None)                 в отчёт (comments.jsonl) добавлена запись
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.log = ProfileLog(log, {"engine": self})
        self.show_name = False   # окно включает, когда профилей больше одного
        pid = cfg["id"]
        self.done_file = done_file(cfg)
        self.media_dir = MEDIA_DIR / pid
        # Промпт передаём файлом: многострочный текст в аргументах ломается в cmd.exe
        self.system_prompt_file = BASE / f"_system_prompt_{pid}.txt"
        # Пустые рабочие папки: agy и Codex не видят файлы проекта
        self.agy_workspace = BASE / f"_agy_workspace_{pid}"
        self.codex_workspace = BASE / f"_codex_workspace_{pid}"
        self.events: queue.Queue = queue.Queue()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.client: TelegramClient | None = None
        self.pending: dict[str, Pending] = {}
        self.done_posts = set(self.done_file.read_text().split()) if self.done_file.exists() else set()
        self._image_bag: list[Path] = []
        self._paste_bag: list[str] = []
        self._last_paste = ""
        self._seen_groups: dict[int, None] = {}   # альбомы, уже взятые в работу (по порядку — для чистки)
        # Посты, уже пришедшие уведомлением или найденные опросом, — чтобы второй путь их не взял
        self._seen_msgs: dict[tuple[int, int], None] = {}
        self._poll_task: asyncio.Task | None = None
        self._linked: dict[int, object] = {}   # канал → его группа обсуждения (None — её нет)
        self._gen_lock: asyncio.Lock | None = None
        self._api_client = None
        self._api_client_key = None
        self._gemini_client = None
        self._gemini_client_key = None
        self._openai_client = None
        self._openai_client_key = None
        self._qr_task: asyncio.Task | None = None
        self._dialogs_loaded = False   # список чатов подгружен (нужен, чтобы найти закрытый канал по id)
        self.inflight: set[str] = set()   # ключи постов, которые сейчас обрабатываются
        self._manual_seq = itertools.count(2)   # номера повторных вариантов одного поста
        self._phone = ""
        self.channel_names: dict[int, str] = {}
        self._watched: dict[str, object] = {}   # запись из списка каналов → найденный канал, который слушаем
        self._channels_lock: asyncio.Lock | None = None
        self.running = False
        self.status = "stopped"
        self.me_name = ""

    # --- служебное ---

    def _emit(self, kind, data=None):
        if kind == "status":
            self.status = data
        elif kind == "me":
            self.me_name = data
        self.events.put((kind, data))

    def _submit(self, coro):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        fut.add_done_callback(self._report_crash)
        return fut

    def _report_crash(self, fut):
        if not fut.cancelled() and fut.exception():
            self.log.error("Ошибка: %s", fut.exception())

    # --- запуск / остановка / вход ---

    def start(self):
        self._submit(self._start())

    def stop(self):
        self._submit(self._stop())

    def close(self):
        """Окончательно: отключиться и остановить поток движка (профиль удаляют)."""
        try:
            self._submit(self._stop()).result(timeout=5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    async def _start(self):
        if self.client:
            await self._stop()
        self._emit("status", "connecting")
        self._gen_lock = asyncio.Lock()
        self._channels_lock = asyncio.Lock()
        self._dialogs_loaded = False   # новое подключение — список чатов загрузим заново при надобности
        if not await self._connect():
            return
        if await self.client.is_user_authorized():
            await self._after_login()
        else:
            self._emit("status", "login")
            self._emit("login_needed")

    async def _connect(self) -> bool:
        """Подключиться к Telegram с сессией профиля. Не вышло — в журнале причина, статус «остановлено»."""
        cfg = self.cfg
        try:
            proxy = telegram_proxy(cfg)
        except ValueError as e:
            self._emit("status", "stopped")
            self.log.error("Прокси: %s", e)
            return False
        kw = {}
        if proxy and proxy["type"] == "mtproxy":
            kw = {"connection": connection.ConnectionTcpMTProxyRandomizedIntermediate,
                  "proxy": (proxy["host"], proxy["port"], proxy["secret"])}
        elif proxy:
            kw = {"proxy": {"proxy_type": proxy["type"], "addr": proxy["host"], "port": proxy["port"],
                            "username": proxy["user"], "password": proxy["password"], "rdns": True}}
        if proxy:
            self.log.info("Подключаюсь к Telegram через прокси %s", proxy_label(proxy))
        api_id, api_hash = telegram_app(cfg)
        self.client = TelegramClient(str(BASE / cfg["session_name"]), api_id, api_hash, **kw)
        try:
            await self.client.connect()
        except Exception as e:
            self.client = None
            self._emit("status", "stopped")
            if proxy:
                self.log.error("Не удалось подключиться к Telegram через прокси %s: %s — проверьте, "
                               "что VPN включён и адрес прокси верный", proxy_label(proxy), e)
            else:
                self.log.error("Не удалось подключиться к Telegram: %s — если Telegram у вас "
                               "заблокирован, включите VPN (см. «Настройки» → «Продвинутые настройки» → «Прокси»)", e)
            return False
        return True

    async def _stop(self):
        if self._qr_task:
            self._qr_task.cancel()
            self._qr_task = None
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None
        if self.client:
            await self.client.disconnect()
            self.client = None
        for p in list(self.pending.values()):
            self._finish(p, "skipped")
        if self.running:
            self.log.info("Остановлено")
        self.running = False
        self._emit("status", "stopped")

    def logout(self):
        """Выйти из аккаунта Telegram: сеанс завершается и на сервере Telegram, файл сессии удаляется.
        Следующий запуск откроет окно входа — можно войти в другой аккаунт.
        Событие ("logged_out", ok): ok=False — сеанс на сервере завершить не удалось (нет связи)."""
        return self._submit(self._logout())

    async def _logout(self):
        if self._qr_task:
            self._qr_task.cancel()
            self._qr_task = None
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None
        self.running = False   # не пишем «Остановлено» — ниже своё сообщение
        if not self.client and session_files(self.cfg)[0].exists():
            self._emit("status", "connecting")
            await self._connect()   # не вышло — файл сессии всё равно удалим ниже
        ok = self.client is not None or not session_files(self.cfg)[0].exists()
        if self.client:
            try:
                if await self.client.is_user_authorized():
                    if await self.client.log_out():
                        self.client = None   # log_out сам отключился и удалил файл; клиент больше не годен
                    else:
                        ok = False
            except Exception as e:
                self.log.warning("Не удалось завершить сеанс на сервере Telegram: %s", e)
                ok = False
        await self._stop()   # отключиться (файл сессии закрывается) и убрать очередь
        for f in session_files(self.cfg):
            try:
                f.unlink(missing_ok=True)
            except OSError as e:
                self.log.error("Не удалось удалить %s: %s", f.name, e)
        was = self.me_name
        self.me_name = ""
        self.log.info("Вышли из аккаунта Telegram%s", f" «{was}»" if was else "")
        if not ok:
            self.log.warning("Сеанс на сервере Telegram мог остаться — завершите его в Telegram: "
                             "Настройки → Устройства")
        self._emit("logged_out", ok)

    def _login_error(self, text: str):
        self.log.warning("Вход в Telegram: %s", text)
        self._emit("login_error", text)

    def send_code(self, phone: str):
        async def go():
            self._phone = phone.strip()
            try:
                await self.client.send_code_request(self._phone)
                self._emit("code_sent")
            except API_KEY_ERRORS:
                self._login_error(api_key_error(self.cfg))
            except Exception as e:
                self._login_error(f"Не удалось отправить код: {e}")
        self._submit(go())

    def sign_in_code(self, code: str):
        async def go():
            try:
                await self.client.sign_in(self._phone, code.strip())
            except errors.SessionPasswordNeededError:
                self._emit("password_needed")
                return
            except errors.FloodWaitError as e:
                self._login_error(flood_wait_error(e))
                return
            except Exception as e:
                self._login_error(f"Код не подошёл: {e}")
                return
            await self._after_login()
        self._submit(go())

    def sign_in_password(self, password: str):
        if not self.client:   # окно входа открыто, а подключения уже нет
            return None

        async def go():
            client = self.client
            # Иначе Telethon молча ждёт FloodWait до минуты, и кажется, что «ничего не происходит»
            threshold = client.flood_sleep_threshold
            client.flood_sleep_threshold = 0
            try:
                await client.sign_in(password=password)
            except errors.PasswordHashInvalidError:
                self._login_error("Неверный облачный пароль. Это пароль двухэтапной аутентификации Telegram, "
                                  "не код из SMS. Забыли — Telegram → Настройки → Конфиденциальность → "
                                  "Облачный пароль.")
                return
            except errors.FloodWaitError as e:
                self._login_error(flood_wait_error(e))
                return
            except Exception as e:
                self._login_error(f"Пароль не подошёл: {e}")
                return
            finally:
                client.flood_sleep_threshold = threshold
            await self._after_login()
        return self._submit(go())

    def start_qr(self):
        async def go():
            if not self.client:   # окно входа открыто, а подключения уже нет
                return
            if self._qr_task:
                self._qr_task.cancel()
            self._qr_task = asyncio.current_task()
            try:
                qr = await self.client.qr_login()
                while True:
                    self._emit("qr", qr.url)
                    try:
                        await qr.wait(timeout=30)
                        break
                    except asyncio.TimeoutError:
                        await qr.recreate()
            except errors.SessionPasswordNeededError:
                self._qr_task = None
                self._emit("password_needed")
                return
            except API_KEY_ERRORS:
                self._qr_task = None
                self._emit("login_error", api_key_error(self.cfg))
                return
            self._qr_task = None
            await self._after_login()
        self._submit(go())

    def cancel_login(self):
        self.stop()

    async def _resolve_channel(self, name: str, join: bool = False):
        """Канал по записи из списка (см. normalize_channel). ValueError — с понятной причиной.
        join — аккаунт не в канале: вступить и выключить уведомления (каналы из списка в настройках;
        для поста по ссылке не вступаем)."""
        from telethon.tl import functions, types
        if name.startswith("t.me/+"):   # ссылка-приглашение в закрытый канал
            invite = name[len("t.me/+"):]
            try:
                inv = await self.client(functions.messages.CheckChatInviteRequest(invite))
            except (errors.InviteHashExpiredError, errors.InviteHashInvalidError):
                raise ValueError("ссылка-приглашение недействительна или устарела")
            if isinstance(inv, types.ChatInviteAlready):
                return inv.chat
            if not join:
                raise ValueError("аккаунт не состоит в этом канале — вступите в него по ссылке в Telegram")
            upd = await self._join(functions.messages.ImportChatInviteRequest(invite))
            ent = next((c for c in getattr(upd, "chats", []) if isinstance(c, types.Channel)), None)
            if ent is None:
                raise ValueError("вступили по ссылке, но Telegram не вернул канал — перезапустите аккаунт")
            await self._after_join(ent)
            return ent
        if name.startswith("t.me/c/"):   # закрытый канал по id
            peer = int("-100" + name[len("t.me/c/"):])
            try:
                return await self.client.get_entity(peer)
            except ValueError:
                pass
            # Telegram отдаёт закрытый канал по id, только если он есть в списке чатов аккаунта
            if not self._dialogs_loaded:
                await self.client.get_dialogs()
                self._dialogs_loaded = True
            try:
                return await self.client.get_entity(peer)
            except ValueError:
                raise ValueError("аккаунт не состоит в этом закрытом канале — по ссылке на пост вступить "
                                 "нельзя, укажите вместо неё ссылку-приглашение t.me/+…")
        ent = await self.client.get_entity(name)
        if join and getattr(ent, "left", False):   # публичный канал, аккаунт в нём не состоит
            await self._join(functions.channels.JoinChannelRequest(ent))
            await self._after_join(ent)
        return ent

    async def _join(self, request):
        """Вступить в канал (запрос Telegram). Ошибки — ValueError с понятной причиной."""
        try:
            res = await self.client(request)
        except errors.InviteRequestSentError:
            raise ValueError("в канал вступают по заявке — она отправлена; когда её одобрят, "
                             "перезапустите аккаунт")
        except errors.ChannelsTooMuchError:
            raise ValueError("аккаунт уже состоит в слишком многих каналах и группах (лимит Telegram — 500), "
                             "выйдите из ненужных")
        except errors.FloodWaitError as e:
            raise ValueError(f"Telegram просит подождать {wait_text(e.seconds)} перед вступлением в канал — "
                             "перезапустите аккаунт позже")
        except (errors.ChannelPrivateError, errors.ChannelInvalidError):
            raise ValueError("канал закрыт или аккаунт в нём забанен — вступить не получилось")
        await asyncio.sleep(JOIN_PAUSE)   # несколько вступлений подряд — не частим, чтобы не словить FloodWait
        return res

    async def _after_join(self, ent):
        """Только что вступили: выключаем уведомления канала навсегда — читает его программа, не человек."""
        from telethon.tl import functions, types
        title = self._channel_title(ent)
        try:
            await self.client(functions.account.UpdateNotifySettingsRequest(
                peer=types.InputNotifyPeer(await self.client.get_input_entity(ent)),
                settings=types.InputPeerNotifySettings(mute_until=MUTE_FOREVER)))
        except errors.RPCError as e:
            self.log.warning("Подписался на канал %s, но выключить уведомления не вышло: %s", title, e)
            return
        self.log.info("Подписался на канал %s, уведомления выключены", title)

    @staticmethod
    def _channel_title(ent) -> str:
        return "@" + ent.username if getattr(ent, "username", None) else getattr(ent, "title", "канал")

    async def _watch_channels(self):
        """Сверяет слушаемые каналы со списком в настройках. Ищет в Telegram только новые записи,
        уже найденные берёт из памяти."""
        old = self._watched
        self._watched = {}
        for name in channels(self.cfg):
            if name in old:
                self._watched[name] = old[name]
                continue
            try:
                ent = await self._resolve_channel(name, join=True)
            except Exception as e:
                self.log.error("Канал %s пропускаю: %s", channel_label(name), e)
                continue
            self._watched[name] = ent
            self.channel_names[utils.get_peer_id(ent)] = self._channel_title(ent)
        self.client.remove_event_handler(self._on_new_post)
        if self._watched:
            self.client.add_event_handler(self._on_new_post,
                                          events.NewMessage(chats=list(self._watched.values())))

    def _watched_titles(self) -> str:
        return ", ".join(self._channel_title(e) for e in self._watched.values())

    def update_channels(self):
        """Список каналов поменяли в настройках — переподписаться без перезапуска."""
        async def go():
            async with self._channels_lock:   # ждём, если как раз идёт вход
                if not self.running:   # не подключены — новый список возьмётся при запуске
                    return
                before = {utils.get_peer_id(e) for e in self._watched.values()}
                await self._watch_channels()
                after = {utils.get_peer_id(e) for e in self._watched.values()}
                if before == after:
                    return
                if self._watched:
                    self.log.info("Список каналов обновлён, слушаю: %s", self._watched_titles())
                else:
                    self.log.error("Ни один канал не найден — новые посты не придут, "
                                   "проверьте список в «Настройках»")
        if self._channels_lock:
            self._submit(go())

    async def _after_login(self):
        cfg = self.cfg
        me = await self.client.get_me()
        async with self._channels_lock:
            self._watched = {}
            self.channel_names = {}
            await self._watch_channels()
            if not self._watched:
                self.log.error("Ни один канал не найден — проверьте список в «Настройках»")
                await self._stop()
                return
            self.running = True
        if self._poll_task:
            self._poll_task.cancel()
        self._poll_task = asyncio.ensure_future(self._poll_channels())
        self._emit("me", me.first_name)
        self._emit("status", "running")
        self.log.info("Вошли как %s, слушаю каналы: %s", me.first_name, self._watched_titles())
        self.log.info("Картинок для комментариев: %d", len(list_images(cfg)))

    # --- картинки ---

    def pick_image(self, force=False) -> Path | None:
        """Перемешанная «колода»: каждая картинка выпадет по разу, потом новый круг."""
        if not force and random.random() > self.cfg.get("attach_image_chance", 1.0):
            return None
        if not self._image_bag:
            self._image_bag = list_images(self.cfg)
            random.shuffle(self._image_bag)
        return self._image_bag.pop() if self._image_bag else None

    def reset_deck(self):
        self._image_bag = []

    # --- пасты (режим без нейросети) ---

    @property
    def no_ai(self) -> bool:
        return self.cfg.get("backend") == "pastes"

    def pick_paste(self, avoid: str = "") -> str:
        """Как с картинками: колода — каждая паста по разу, потом новый круг.
        avoid — паста, которую не брать подряд (по умолчанию — последняя выданная)."""
        avoid = avoid or self._last_paste
        pastes = [x for x in self.cfg.get("pastes") or [] if x.strip()]
        if not pastes:
            raise RuntimeError("список паст пуст — «Настройки» → «Нейросеть»")
        # Список могли поменять в настройках — удалённые пасты из колоды убираем
        keep = set(pastes)
        bag = [x for x in self._paste_bag if x in keep]
        if not bag or (bag == [avoid] and len(keep) > 1):   # новый круг
            bag = list(pastes)
            random.shuffle(bag)
        # Одна и та же паста дважды подряд выглядит как спам — на стыке кругов и при «Другой пасте»
        if bag[-1] == avoid and len(bag) > 1:
            i = next((i for i, x in enumerate(bag) if x != avoid), 0)
            bag[i], bag[-1] = bag[-1], bag[i]
        self._paste_bag = bag
        self._last_paste = bag.pop()
        return self._last_paste

    # --- обработка постов ---

    async def _collect_post(self, msg, wait=True):
        """Возвращает (id для коммента, текст, список сообщений с медиа). Склеивает альбомы."""
        if not msg.grouped_id:
            text = "\n\n".join(t for t in (msg.raw_text, self._poll_text(msg)) if t)
            return msg.id, text, [msg]
        # Альбом публикуется целиком, на сервере все части есть сразу; пауза — запас на случай
        # задержек. Моментальному режиму важнее скорость
        if wait:
            await asyncio.sleep(2)
        around = await self.client.get_messages(msg.chat_id,
                                                ids=list(range(msg.id - 10, msg.id + 11)))
        parts = sorted((m for m in around if m and m.grouped_id == msg.grouped_id),
                       key=lambda m: m.id)
        text = next((m.raw_text for m in parts if m.raw_text), "")
        return parts[0].id, text, parts

    @staticmethod
    def _poll_text(msg) -> str:
        """Опрос как текст: вопрос, варианты и, если уже голосовали, проценты — у поста-опроса
        нет обычного текста, без этого он пропускался бы."""
        media = getattr(msg, "poll", None)
        if not media:
            return ""

        def plain(t):   # в новых версиях Telegram — TextWithEntities, в старых — строка
            return getattr(t, "text", t) or ""

        poll = media.poll
        votes, total = {}, 0
        results = media.results
        # Голоса бывают скрыты до закрытия опроса — тогда без процентов
        if (results and results.results and results.total_voters
                and all(r.voters is not None for r in results.results)):
            total = results.total_voters
            votes = {r.option: r.voters for r in results.results}
        lines = [f"Опрос: {plain(poll.question)}"]
        for a in poll.answers:
            share = f" — {round(votes.get(a.option, 0) * 100 / total)}%" if total else ""
            lines.append(f"• {plain(a.text)}{share}")
        if total:
            lines.append(f"Проголосовали: {total}")
        return "\n".join(lines)

    async def _download_post_images(self, parts, folder: Path) -> list[Path]:
        """Качает фото (и превью видео) из поста во временную папку поста."""
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        files = []
        for m in parts:
            if len(files) >= self.cfg.get("max_post_images", 4):
                break
            target = folder / f"img{len(files) + 1}.jpg"
            try:
                if m.photo:
                    path = await self.client.download_media(m, file=str(target))
                elif m.video or m.gif:
                    path = await self.client.download_media(m, file=str(target), thumb=-1)
                else:
                    continue
                if path:
                    files.append(Path(path))
            except Exception as e:
                self.log.warning("Не удалось скачать медиа из #%s: %s", m.id, e)
        return files

    def _is_sensitive(self, text: str) -> str | None:
        low = text.lower()
        return next((k for k in self.cfg.get("skip_keywords", []) if k and k.lower() in low), None)

    async def _on_new_post(self, event):
        if self._first_sight(event.message):
            await self._handle_post(event.message, manual=False)

    def _first_sight(self, msg) -> bool:
        """Пост видим впервые? Его приносят и уведомление Telegram, и опрос — берём только первый."""
        k = (msg.chat_id, msg.id)
        if k in self._seen_msgs:
            return False
        self._seen_msgs[k] = None
        if len(self._seen_msgs) > 2000:   # программа работает неделями — старые не нужны
            del self._seen_msgs[next(iter(self._seen_msgs))]
        return True

    def _polling_on(self) -> bool:
        """Опрос каналов — дополнение к моментальной публикации в автоматическом режиме."""
        cfg = self.cfg
        return bool(cfg.get("poll_channels") and cfg.get("publish_mode") == "instant"
                    and not cfg.get("confirm_before_post", True))

    async def _poll_channels(self):
        """Посты крупных каналов Telegram присылает с задержкой — бывает, до минуты. При моментальной
        публикации можно не ждать: раз в несколько секунд одним запросом узнаём номер последнего
        сообщения в каждом канале, а новое забираем сами. Уведомления при этом работают как раньше —
        что придёт первым, то и возьмём."""
        last: dict[int, int] = {}   # канал → последний известный пост
        was_on, last_error, fresh = False, "", True
        pace = PollPace(self._poll_interval())
        while self.running:
            on = self._polling_on()
            pace.set_base(self._poll_interval())
            if on != was_on:
                if on:
                    self.log.info("Сам проверяю каналы каждые %g сек — не жду уведомлений Telegram", pace.base)
                else:
                    self.log.info("Проверка каналов выключена — новые посты по уведомлениям Telegram")
                last.clear()   # при включении заново запомним, что уже вышло, — старое не возьмём
                was_on, fresh = on, True
            if on and self._watched:
                try:
                    await self._poll_once(last, report_missing=fresh)
                    last_error, fresh = "", False
                    if pace.calm(time.monotonic()):
                        self.log.info("Проверка каналов: снова каждые %g сек", pace.cur)
                except asyncio.CancelledError:
                    raise
                except errors.FloodWaitError as e:
                    slower = pace.flood(time.monotonic())
                    self.log.warning("Проверка каналов: Telegram просит подождать %s сек — дальше проверяю "
                                     "каждые %g сек, через пару минут без таких просьб снова чаще",
                                     e.seconds, slower)
                    await asyncio.sleep(e.seconds + 1)
                    continue
                except Exception as e:   # нет связи и т.п. — пробуем дальше, в лог одну и ту же ошибку раз
                    if str(e) != last_error:
                        self.log.warning("Проверка каналов не удалась: %s", e)
                    last_error = str(e)
            await asyncio.sleep(pace.cur)

    def _poll_interval(self) -> float:
        try:
            return max(POLL_MIN_SEC, float(self.cfg.get("poll_interval_sec") or 3))
        except (TypeError, ValueError):
            return 3.0

    async def _poll_once(self, last: dict[int, int], report_missing: bool):
        from telethon.tl import functions, types
        ents = {utils.get_peer_id(e): e for e in self._watched.values()}
        tops = {}
        ids = list(ents)
        for i in range(0, len(ids), 100):   # в одном запросе — до 100 чатов
            # flood_sleep_threshold=0: иначе Telethon молча ждёт FloodWait до минуты, и мы не узнаём,
            # что проверять надо реже
            res = await self.client(functions.messages.GetPeerDialogsRequest(
                peers=[types.InputDialogPeer(utils.get_input_peer(ents[pid])) for pid in ids[i:i + 100]]),
                flood_sleep_threshold=0)
            tops.update({utils.get_peer_id(d.peer): d.top_message for d in res.dialogs})
        if report_missing:
            missing = [self._channel_title(ents[pid]) for pid in ents if pid not in tops]
            if missing:
                self.log.info("Не проверяю %s — аккаунт не подписан, посты придут по уведомлениям",
                              ", ".join(missing))
        now = datetime.now(timezone.utc)
        for pid, top in tops.items():
            prev = last.get(pid)
            last[pid] = max(prev or 0, top)
            if prev is None or top <= prev or pid not in ents:
                continue
            msgs = await self.client.get_messages(ents[pid], min_id=prev, limit=20)
            for m in reversed(msgs):
                # Старое (после долгого обрыва связи) — не спешим: придёт уведомлением, если придёт
                if (not isinstance(m, types.Message) or (now - m.date).total_seconds() > 300
                        or not self._first_sight(m)):
                    continue
                task = asyncio.ensure_future(self._handle_post(m, manual=False, polled=True))
                task.add_done_callback(self._report_crash)

    def take_latest_post(self, channel: str | None = None):
        """Взять последний пост канала — удобно, чтобы проверить промпт."""
        async def go():
            name = normalize_channel(channel or "") or channels(self.cfg)[0]
            try:
                ent = await self._resolve_channel(name)
            except (ValueError, errors.RPCError) as e:
                self.log.warning("Канал %s не найден: %s", channel_label(name), e)
                return
            msgs = await self.client.get_messages(ent, limit=1)
            if not msgs:
                self.log.warning("В канале %s нет постов", channel_label(name))
                return
            self.channel_names.setdefault(utils.get_peer_id(ent), self._channel_title(ent))
            await self._handle_post(msgs[0], manual=True)
        self._submit(go())

    def take_post_by_link(self, link: str):
        """Взять конкретный пост по ссылке — канал может и не быть в списке."""
        async def go():
            try:
                peer, post_id = parse_post_link(link)
            except ValueError as e:
                self.log.warning("Ссылка на пост: %s", e)
                return
            key = f"t.me/c/{str(peer)[4:]}" if isinstance(peer, int) else peer   # -100<id> → t.me/c/<id>
            try:
                ent = await self._resolve_channel(key)
            except (ValueError, errors.RPCError) as e:
                self.log.warning("Канал %s не найден: %s", channel_label(key), e)
                return
            msg = await self.client.get_messages(ent, ids=post_id)
            name = self._channel_title(ent)
            if not msg:
                self.log.warning("Пост #%s в %s не найден — удалён или ссылка неверная", post_id, name)
                return
            self.channel_names[utils.get_peer_id(ent)] = name
            await self._handle_post(msg, manual=True)
        self._submit(go())

    async def _handle_post(self, msg, manual: bool, polled: bool = False):
        cfg = self.cfg
        if msg.grouped_id and not manual:
            if msg.grouped_id in self._seen_groups:   # альбом уже обрабатывается
                return
            # Проверка и отметка — до первого await, иначе части альбома проскочат обе
            self._seen_groups[msg.grouped_id] = None
            if len(self._seen_groups) > 500:   # программа работает неделями — старые не нужны
                del self._seen_groups[next(iter(self._seen_groups))]

        confirm = manual or cfg.get("confirm_before_post", True)
        instant = self._instant(confirm)
        post_id, post_text, parts = await self._collect_post(msg, wait=not instant)
        key = f"{msg.chat_id}:{post_id}"
        queued = any(q.post_key == key for q in self.pending.values()) or key in self.inflight
        if not manual:
            # Сам по себе каждый пост комментируем один раз
            if queued or key in self.done_posts:
                return
        else:
            # Взятый вручную — всегда новый вариант, даже если комментарий уже есть или ждёт в очереди
            if key in self.done_posts:
                self.log.info("Под постом #%s уже есть ваш комментарий — готовлю ещё один", post_id)
            elif queued:
                self.log.info("Пост #%s уже в очереди — готовлю ещё один вариант", post_id)
            if queued or key in self.pending:
                key = f"{key}#{next(self._manual_seq)}"
        # Занимаем ключ сразу, до следующего await: иначе тот же пост, взятый в это время вручную
        # или пришедший ещё раз, получит тот же ключ. Пока пост в работе — выход и обновление ждут
        self.inflight.add(key)
        try:
            await self._take_post(msg, key, post_id, post_text, parts, manual, confirm, instant, polled)
        finally:
            self.inflight.discard(key)

    async def _take_post(self, msg, key, post_id, post_text, parts, manual, confirm, instant, polled=False):
        cfg = self.cfg
        chan = self.channel_names.get(msg.chat_id, "")
        # Сколько прошло с выхода поста — видно, не опаздывает ли сам Telegram с уведомлением.
        # «нашла проверка» — пост нашёл опрос каналов раньше, чем пришло уведомление
        lag = "" if manual else (f" (вышел {(datetime.now(timezone.utc) - msg.date).total_seconds():.0f} сек назад"
                                 f"{', нашла проверка' if polled else ''})")
        self.log.info("Новый пост %s #%s%s: %s", chan, post_id, lag, post_text[:80].replace("\n", " "))

        see_images = cfg.get("send_post_images", False) and not self.no_ai
        has_media = any(m.photo or m.video or m.gif for m in parts)
        # Пасте текст поста не нужен — комментируем и посты из одних картинок/видео
        if not post_text.strip() and not (has_media and (see_images or self.no_ai)):
            self.log.info("Пост #%s без текста — пропуск", post_id)
            return
        word = self._is_sensitive(post_text)
        if word and not manual:
            self.log.info("Пост #%s: стоп-слово «%s» — пропуск", post_id, word)
            return

        p = Pending(key=key, chat_id=msg.chat_id, post_id=post_id, post_text=post_text, channel=chan,
                    profile=cfg["id"])
        # В моментальном режиме важна скорость: проверка прав — лишний запрос, а отказ Telegram
        # всё равно остановит работу на заготовке, до запроса к нейросети
        if not instant:
            block = await self._check_rights(p)
            if block:
                (self.log.warning if manual else self.log.info)("Пост #%s %s: %s — пропуск", post_id, chan, block)
                return
        await self._comment_on(p, parts, confirm, instant, see_images and has_media)

    async def _find_thread(self, p: Pending, parts) -> bool:
        """Моментальный режим: найти копию поста в группе обсуждения как можно раньше.
        False — у поста точно нет обсуждения.

        Telegram создаёт копию через несколько секунд после поста, а до этого на запрос обсуждения
        отвечает «подождите 2 сек» — Telethon выжидает молча, кусками по 2 секунды. Поэтому
        параллельно опрашиваем последние сообщения группы (раз в 0,15 с, только пока
        ждём копию этого поста): копия видна там сразу, как появится.
        Что ответит первым, то и берём. Не нашли — отправка спросит обсуждение сама.
        Опрашиваем, только если у поста есть пометка о комментариях: бывают посты без обсуждения,
        и копия под ними не появится. У альбома пометка только на одной из частей."""
        from telethon.tl import functions

        async def ask():
            d = await self.client(functions.messages.GetDiscussionMessageRequest(p.chat_id, p.post_id))
            top = min(d.messages, key=lambda m: m.id)
            group = next(c for c in d.chats if utils.get_peer_id(c) == utils.get_peer_id(top.peer_id))
            return utils.get_input_peer(group), top.id

        async def poll():
            if p.chat_id not in self._linked:
                full = await self.client(functions.channels.GetFullChannelRequest(p.chat_id))
                gid = full.full_chat.linked_chat_id
                group = next((c for c in full.chats if c.id == gid), None) if gid else None
                self._linked[p.chat_id] = utils.get_input_peer(group) if group else None
            group = self._linked[p.chat_id]
            if not group:   # группы нет — ответ за запросом обсуждения
                raise LookupError("у канала нет группы обсуждения")
            channel_id = utils.resolve_id(p.chat_id)[0]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                # Обычно ответ за 0,15 с. Дольше — Telegram попросил подождать и Telethon выжидает:
                # опрос бросаем, чтобы не нагружать аккаунт, остаётся запрос обсуждения
                h = await asyncio.wait_for(self.client(
                    functions.messages.GetHistoryRequest(group, 0, None, 0, 10, 0, 0, 0)), 1.5)
                for m in h.messages:
                    f = getattr(m, "fwd_from", None)
                    if (f and f.saved_from_msg_id == p.post_id
                            and getattr(f.saved_from_peer, "channel_id", None) == channel_id):
                        return group, m.id
                await asyncio.sleep(0.15)
            raise LookupError("копия поста в группе не появилась")   # остаётся запрос обсуждения

        has_comments = any(m.replies and m.replies.comments for m in parts)
        tasks = [asyncio.ensure_future(ask())] + ([asyncio.ensure_future(poll())] if has_comments else [])
        try:
            pending = set(tasks)
            while pending:
                done, pending = await asyncio.wait(pending, timeout=40, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    return True
                for t in done:
                    if not t.exception():
                        p.reply_peer, p.reply_to = t.result()
                        p.thread_at = time.monotonic()
                        return True
                    if isinstance(t.exception(), errors.MsgIdInvalidError):   # обсуждения у поста нет
                        return False
                    self.log.debug("Пост #%s: обсуждение не найдено: %s", p.post_id, t.exception())
            return True
        finally:
            for t in tasks:
                t.cancel()

    async def _check_rights(self, p: Pending) -> str:
        """Можно ли комментировать пост; "" — можно. Заодно запоминает в p группу обсуждения
        и что в ней разрешено (картинки, текст без картинки).

        Права в группе обсуждения смотрим заранее, чтобы не тратить запрос к нейросети.
        Если проверить не удалось — не мешаем: точный ответ всё равно даст отправка.
        """
        from telethon.tl import functions, types
        try:
            d = await self.client(functions.messages.GetDiscussionMessageRequest(p.chat_id, p.post_id))
            # Как в Telethon (comment_to): пост в группе — первое из сообщений обсуждения
            top = min(d.messages, key=lambda m: m.id)
            group = next(c for c in d.chats if utils.get_peer_id(c) == utils.get_peer_id(top.peer_id))
        except errors.MsgIdInvalidError:
            return "у поста нет обсуждения"
        except errors.ChannelPrivateError:
            return SEND_ERRORS[errors.ChannelPrivateError].lower()
        except Exception as e:   # сеть, неожиданный ответ — решит сама отправка
            self.log.debug("Права в обсуждении поста #%s не проверены: %s", p.post_id, e)
            return ""
        if isinstance(group, types.ChannelForbidden):
            return "аккаунт забанен в группе обсуждения"
        p.reply_peer, p.reply_to = utils.get_input_peer(group), top.id
        p.thread_at = time.monotonic()
        # У «min»-версии канала личные права недостоверны; админам ограничения не страшны
        if not isinstance(group, types.Channel) or group.min or group.creator or group.admin_rights:
            return ""
        own, everyone = group.banned_rights, group.default_banned_rights
        if group.left and group.join_to_send:
            return "писать в обсуждении могут только участники группы — вступите в неё этим аккаунтом"
        if own and own.send_messages:
            until = own.until_date
            # Срок вне (0; 366 дней] Telegram считает вечным — дату тогда не пишем
            soon = until and timedelta(0) < until - datetime.now(timezone.utc) < timedelta(days=366)
            return ("аккаунту запрещено писать в группе обсуждения"
                    + (f" до {until.astimezone():%d.%m %H:%M}" if soon else ""))
        if everyone and everyone.send_messages:
            return "в группе обсуждения писать могут только админы"
        rights = [r for r in (own, everyone) if r]
        p.media_ok = not any(r.send_media or r.send_photos for r in rights)
        p.plain_ok = not any(r.send_plain for r in rights)
        if not p.plain_ok and not (p.media_ok and list_images(self.cfg)):
            return "в группе обсуждения можно писать только с картинкой, а картинок нет или они запрещены"
        return ""

    def busy_auto(self) -> int:
        """Сколько постов в работе вне очереди подтверждения — автопубликация ещё не закончена."""
        return len(self.inflight - self.pending.keys())

    def _instant(self, confirm: bool) -> bool:
        """Моментальная публикация: только в автоматическом режиме и если есть заготовки
        (без заготовок — обычная публикация с задержкой). Без нейросети заготовки не нужны:
        паста готова сразу и уходит обычным путём, только без паузы (см. _comment_on)."""
        return (not confirm and not self.no_ai and self.cfg.get("publish_mode") == "instant"
                and bool(self.cfg.get("instant_comments")))

    async def _comment_on(self, p: Pending, parts, confirm: bool, instant: bool, with_images: bool):
        cfg, post_id = self.cfg, p.post_id
        if instant:
            if not await self._find_thread(p, parts):
                self.log.info("Пост #%s %s: у поста нет обсуждения — пропуск", post_id, p.channel)
                return
            p.comment = p.generated = random.choice(cfg["instant_comments"])
            p.source = "заготовка"
            # Заготовка — только текст: ей не ждать загрузки картинки. Картинка придёт вместе
            # с настоящим комментарием
            p.later_image = self.pick_image()
            self.log.info("Пост #%s: сразу публикую заготовку «%s», настоящий комментарий заменит её",
                          post_id, p.comment)
            if not await self._send(p):
                if not p.plain_forbidden:
                    return
                # Без картинки в обсуждении писать нельзя — заготовка уходит с картинкой сразу
                p.image, p.later_image, p.error = self.pick_image(force=True), None, ""
                if not p.image or not await self._send(p):
                    return
        if with_images:
            # Своя папка у каждого варианта: картинки двух вариантов одного поста не мешают друг другу
            folder = self.media_dir / p.key.replace(":", "_").replace("#", "_")
            p.post_images = await self._download_post_images(parts, folder)
            self.log.info("Картинок из поста для нейронки: %d", len(p.post_images))

        key, post_text = p.key, p.post_text
        if confirm:
            p.busy = True
            self.pending[key] = p
            self._emit("pending", p)

        if instant:
            await self._replace_placeholder(p)
            self._cleanup(p)
            return

        try:
            p.comment = await self._generate(post_text, p.post_images) or ""
            if p.comment:
                p.source, p.generated = self.source_name(), p.comment
        except Exception as e:
            p.error = self._ai_error(e)
            self.log.error("%s", p.error)
        # Где без картинки писать нельзя — берём её из колоды независимо от «Прикладывать картинку»
        p.image = self.pick_image(force=not p.plain_ok) if p.media_ok else None

        if not p.comment and not p.error:
            self.log.info("Пост #%s: модель решила пропустить (SKIP)", post_id)
            if not confirm:
                self._cleanup(p)
                return
            p.error = "Модель ответила SKIP (тяжёлая тема). Можно перегенерировать или пропустить."

        if confirm:
            p.busy = False
            self._emit("pending_update", p)
            return

        if p.error:
            self._cleanup(p)
            return
        # Пауза перед публикацией — в очереди с таймером: там видно, когда уйдёт, можно отложить
        # или опубликовать сразу
        if self.no_ai and cfg.get("publish_mode") == "instant":
            delay = 0   # «Моментально» без нейросети: паста уже готова
        else:
            delay = random.randint(cfg["delay_min_sec"], max(cfg["delay_min_sec"], cfg["delay_max_sec"]))
        if delay <= 0:   # ждать нечего — сразу публикуем, не мелькая в очереди
            if await self._send(p):
                self._cleanup(p)
            else:   # не ушёл — в очередь с ошибкой: повторить или пропустить решит человек
                self.pending[key] = p
                self._emit("pending", p)
            return
        p.publish_at = time.time() + delay
        self.pending[key] = p
        self._emit("pending", p)
        self.log.info("Пост #%s: опубликую через %s сек — отложить или опубликовать сразу можно в «Очереди»",
                      post_id, delay)
        if await self._wait_schedule(p):
            await self._publish_pending(p)

    async def _wait_schedule(self, p: Pending) -> bool:
        """Ждёт времени автопубликации. True — пора, и p уже помечен busy; False — пост пропустили,
        аккаунт остановили или сняли пост с таймера (тогда он ждёт решения в очереди)."""
        while True:
            if self.pending.get(p.key) is not p or not p.publish_at:
                return False
            # Проверка и пометка busy — без await между ними: кнопка «Опубликовать» из окна
            # выполняется в этом же цикле и не опубликует пост второй раз
            if not p.busy and time.time() >= p.publish_at:
                if p.error or not p.comment.strip():   # новый вариант не удался — решать человеку
                    p.publish_at = 0
                    self.log.warning("Пост #%s: не публикую сам — %s", p.post_id,
                                     p.error or "комментарий пустой")
                    self._emit("pending_update", p)
                    return False
                p.busy = True
                return True
            await asyncio.sleep(0.5)

    async def _publish_pending(self, p: Pending):
        """Отправить пост из очереди; p.busy уже выставлен вызывающим."""
        p.publish_at = 0
        self._emit("pending_update", p)
        ok = await self._send(p)
        p.busy = False
        if ok:
            self._finish(p, "published")
        else:   # остаётся в очереди с ошибкой — повторить или пропустить решит человек
            self._emit("pending_update", p)

    async def _replace_placeholder(self, p: Pending):
        """Заготовка уже под постом — заменить её текст сгенерированным комментарием
        и добавить картинку, отложенную при публикации заготовки."""
        # Картинка загружается в Telegram, пока нейросеть пишет текст
        upload = (asyncio.ensure_future(self.client.upload_file(str(p.later_image)))
                  if p.later_image else None)
        try:
            text = await self._generate(p.post_text, p.post_images)
        except Exception as e:
            if upload:
                upload.cancel()
            self.log.error("%s — под постом #%s остаётся заготовка", self._ai_error(e), p.post_id)
            return
        if not text:
            if upload:
                upload.cancel()
            # Тяжёлая тема: дежурное «Интересно» под таким постом хуже, чем ничего
            try:
                await self.client.delete_messages(p.sent_chat, [p.sent_id])
                self.log.info("Пост #%s: модель решила пропустить (SKIP) — заготовка удалена", p.post_id)
                self._report({"type": "deleted", "id": f"{p.sent_chat}:{p.sent_id}",
                              "reason": "удалена: нейросеть ответила SKIP"})
            except Exception as e:
                self.log.error("Пост #%s: модель ответила SKIP, но заготовку удалить не удалось: %s",
                               p.post_id, e)
            return
        file = None
        if upload:
            try:
                file = await upload
            except Exception as e:
                self.log.warning("Пост #%s: картинку %s загрузить не удалось (%s) — заменю только текст",
                                 p.post_id, p.later_image.name, e)
        if file and len(text) > CAPTION_LIMIT:
            self.log.info("Пост #%s: комментарий длиннее %d символов и в подпись к картинке не помещается — "
                          "заменю без картинки", p.post_id, CAPTION_LIMIT)
            file = None
        try:
            try:
                await self._with_flood_wait(
                    lambda: self.client.edit_message(p.sent_chat, p.sent_id, text, file=file))
            except (errors.FloodWaitError, errors.MessageIdInvalidError, errors.MessageNotModifiedError):
                raise
            except errors.RPCError as e:
                if not file:
                    raise
                # Картинку к заготовке добавить не дали — пусть будет хотя бы настоящий текст
                self.log.warning("Пост #%s: картинку к комментарию добавить не удалось (%s) — "
                                 "заменяю только текст", p.post_id, e)
                file = None
                await self._with_flood_wait(lambda: self.client.edit_message(p.sent_chat, p.sent_id, text))
            self.log.info("✏️ Заготовка под #%s заменена сгенерированным комментарием (картинка: %s)",
                          p.post_id, p.later_image.name if file else "нет")
            rec = {"type": "edited", "id": f"{p.sent_chat}:{p.sent_id}", "comment": text,
                   "source": self.source_name()}
            if file:
                rec["image"] = p.later_image.name
            self._report(rec)
            return
        except errors.MessageNotModifiedError:
            return
        except errors.FloodWaitError as e:
            err = f"Telegram ограничил отправку на {e.seconds} сек"
        except errors.MediaCaptionTooLongError:
            err = "комментарий длиннее 1024 символов — в подпись к картинке не помещается"
        except errors.MessageIdInvalidError:
            err = "заготовку удалили"
        except Exception as e:
            err = str(e)
        self.log.error("Пост #%s: заготовку заменить не удалось (%s)", p.post_id, err)

    def source_name(self) -> str:
        return "паста" if self.no_ai else BACKEND_NAMES.get(self.cfg.get("backend"), "Claude Code")

    def _ai_error(self, e: Exception) -> str:
        return explain_ai_error(BACKEND_NAMES.get(self.cfg.get("backend"), "Claude Code"), str(e))

    async def _generate(self, post_text: str, images: list[Path], wish: str = "",
                        current: str = "") -> str | None:
        if self.no_ai:   # пожелания пасте не передать — просто другая из колоды, не current
            return self.pick_paste(avoid=current)
        async with self._gen_lock:   # по одному запросу к нейросети за раз
            system = pick_variants(prompt_path(self.cfg).read_text(encoding="utf-8")) + SKIP_RULE
            user_msg = f"Текст поста:\n\n{post_text or '(текста нет, только медиа)'}"
            if wish.strip():
                user_msg += f"\n\nПОЖЕЛАНИЯ: {wish.strip()}"
            gen = {"api": self._gen_api, "gemini_cli": self._gen_gemini_cli,
                   "gemini_api": self._gen_gemini_api, "codex": self._gen_codex,
                   "openai_api": self._gen_openai_api, "zai": self._gen_zai,
                   "openai_compat": self._gen_compat}.get(self.cfg.get("backend"), self._gen_claude_code)
            text = human_typography(await gen(system, user_msg, images))
            if text and copies_post(text, post_text):   # слабые модели иногда переписывают пост — пробуем ещё раз
                self.log.warning("Нейросеть переписала текст поста вместо комментария — прошу ещё раз")
                text = human_typography(await gen(system, user_msg, images))
                if text and copies_post(text, post_text):
                    raise RuntimeError("нейросеть дважды переписала текст поста вместо комментария — "
                                       "перегенерируйте или возьмите модель посильнее")
            if not text or text.upper().startswith("SKIP"):
                return None
            return text

    async def _gen_claude_code(self, system: str, user_msg: str, images: list[Path]) -> str:
        cfg = self.cfg
        self.system_prompt_file.write_text(system, encoding="utf-8")
        args = [find_claude(), "-p",
                "--system-prompt-file", str(self.system_prompt_file),
                "--model", cfg.get("model", "sonnet"),
                "--output-format", "text"]
        cwd = None
        if images:
            names = ", ".join(p.name for p in images)
            user_msg += (f"\n\nК посту приложены картинки: {names}. Открой каждую "
                         "инструментом Read, посмотри, что на них, и учти это в комменте. "
                         "В ответе выведи только сам комментарий.")
            args += ["--allowedTools", "Read", "--max-turns", str(len(images) + 2)]
            cwd = str(images[0].parent)
        else:
            args += ["--max-turns", "1"]

        # Чтобы Claude Code не ушёл на платный API вместо подписки
        env = cli_env(drop=("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"))
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env, cwd=cwd,
            creationflags=NO_WINDOW,  # без чёрного окна
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(user_msg.encode("utf-8")),
                timeout=cfg.get("claude_timeout_sec", 120) + 30 * len(images),
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("Claude Code не ответил вовремя")
        if proc.returncode != 0:
            msg = (decode_any(err) or decode_any(out)).strip()
            raise RuntimeError(msg or f"код выхода {proc.returncode}")
        return decode_any(out).strip()

    async def _gen_gemini_cli(self, system: str, user_msg: str, images: list[Path]) -> str:
        """Antigravity CLI: наш промпт кладём как отдельного агента в пустую рабочую папку."""
        cfg = self.cfg
        ws = self.agy_workspace
        shutil.rmtree(ws, ignore_errors=True)
        agent_dir = ws / ".agents" / "agents" / AGY_AGENT
        agent_dir.mkdir(parents=True)
        (agent_dir / "agent.md").write_text(
            f"---\nname: {AGY_AGENT}\ndescription: Пишет один комментарий под пост в Telegram\n---\n"
            + system, encoding="utf-8")
        prompt = user_msg
        if images:
            for img in images:
                shutil.copy(img, ws / img.name)
            prompt += ("\n\nК посту приложены картинки — файлы " + ", ".join(p.name for p in images)
                       + " в текущей папке. Посмотри их и учти в комментарии.")
        prompt += "\n\nВыведи только сам текст комментария, без пояснений."

        timeout = cfg.get("claude_timeout_sec", 120) + 30 * len(images)
        args = [find_agy(), "--agent", AGY_AGENT, "--output-format", "json",
                "--disable-slash-commands", "--print-timeout", f"{timeout}s"]
        if cfg.get("gemini_model"):
            args += ["--model", cfg["gemini_model"]]
        args += ["-p", prompt]
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=cli_env(), cwd=str(ws), creationflags=NO_WINDOW)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout + 15)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("Antigravity не ответил вовремя")
        finally:
            shutil.rmtree(ws, ignore_errors=True)
        text_out, text_err = decode_any(out), decode_any(err)
        if "sign in" in (text_out + text_err).lower() or "authentication required" in (text_out + text_err).lower():
            raise RuntimeError("Не выполнен вход в Google для Antigravity — «Настройки» → «Войти в Google»")
        try:
            data = json.loads(text_out[text_out.index("{"):])
        except ValueError:
            raise RuntimeError((text_err or text_out).strip()[-500:] or f"код выхода {proc.returncode}")
        if data.get("status") != "SUCCESS":
            raise RuntimeError(f"Antigravity: {data.get('error') or data.get('status')}")
        return (data.get("response") or "").strip()

    async def _gen_gemini_api(self, system: str, user_msg: str, images: list[Path]) -> str:
        from google import genai
        from google.genai import errors as gerr, types
        cfg = self.cfg
        key = gemini_key(cfg)
        if self._gemini_client is None or self._gemini_client_key != key:
            self._gemini_client = genai.Client(api_key=key)
            self._gemini_client_key = key
        parts = [types.Part.from_bytes(data=img.read_bytes(),
                                       mime_type=mimetypes.guess_type(img.name)[0] or "image/jpeg")
                 for img in images]
        if images:
            user_msg += "\n\nК посту приложены картинки (выше) — учти, что на них. Выведи только сам комментарий."
        parts.append(user_msg)
        model = cfg.get("gemini_api_model") or GEMINI_API_DEFAULT
        try:
            resp = await asyncio.wait_for(
                self._gemini_client.aio.models.generate_content(
                    model=model, contents=parts,
                    config=types.GenerateContentConfig(
                        system_instruction=system, max_output_tokens=8192,
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))),
                timeout=cfg.get("claude_timeout_sec", 120))
        except asyncio.TimeoutError:
            raise RuntimeError("Gemini API не ответил вовремя")
        except gerr.APIError as e:
            if e.code in (401, 403) or "API key" in str(e.message):
                raise RuntimeError("Ключ Gemini не подходит — проверьте его в «Настройках»")
            if e.code == 429:
                raise RuntimeError("Исчерпан лимит запросов Gemini API — подождите или проверьте тариф")
            if e.code == 404:
                raise RuntimeError(f"Модель {model} не найдена — выберите другую в «Настройках»")
            raise RuntimeError(f"Ошибка Gemini API ({e.code}): {e.message}")
        except Exception as e:
            raise RuntimeError(f"Нет связи с Gemini API: {e}")
        u = resp.usage_metadata
        if u:
            self.log.info("Gemini %s: вход %s ток., выход %s ток.", model,
                     u.prompt_token_count, (u.candidates_token_count or 0) + (u.thoughts_token_count or 0))
        if not resp.text:
            self.log.info("Gemini не вернул текст (сработал фильтр безопасности или пустой ответ)")
            return ""
        return resp.text.strip()

    async def _gen_codex(self, system: str, user_msg: str, images: list[Path]) -> str:
        """Codex CLI по подписке ChatGPT: наш промпт заменяет встроенные инструкции Codex."""
        cfg = self.cfg
        ws = self.codex_workspace
        shutil.rmtree(ws, ignore_errors=True)
        ws.mkdir(parents=True)
        instr, last = ws / "instructions.md", ws / "last_message.txt"
        instr.write_text(system, encoding="utf-8")
        args = [find_codex(), "exec", "--skip-git-repo-check", "--ephemeral",
                "--sandbox", "read-only", "--color", "never", "-C", str(ws),
                "-c", f"model_instructions_file='{instr}'",
                "-c", "project_doc_max_bytes=0",          # не читать AGENTS.md
                "-c", "skills.include_instructions=false",
                "-c", 'web_search="disabled"',
                "-c", 'forced_login_method="chatgpt"',    # только подписка, не API-ключ
                "-o", str(last)]
        for feature in CODEX_FEATURES_OFF:
            args += ["--disable", feature]
        if cfg.get("codex_model"):
            args += ["-m", cfg["codex_model"]]
        args += [f"--image={img}" for img in images]
        if images:
            user_msg += "\n\nК посту приложены картинки — учти, что на них."
        user_msg += "\n\nВыведи только сам текст комментария, без пояснений."
        env = cli_env(drop=("OPENAI_API_KEY", "CODEX_API_KEY"))
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, cwd=str(ws), creationflags=NO_WINDOW)
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(user_msg.encode("utf-8")),
                timeout=cfg.get("claude_timeout_sec", 120) + 30 * len(images))
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("Codex не ответил вовремя")
        try:
            text = last.read_text(encoding="utf-8").strip() if last.exists() else ""
        finally:
            shutil.rmtree(ws, ignore_errors=True)
        if proc.returncode != 0 or not text:
            msg = (decode_any(err) + decode_any(out)).strip()
            low = msg.lower()
            if "not logged in" in low or "401 unauthorized" in low:
                raise RuntimeError("Не выполнен вход в ChatGPT — «Настройки» → «Войти в ChatGPT»")
            if "usage limit" in low or "rate limit" in low:
                raise RuntimeError("Исчерпан лимит подписки ChatGPT для Codex — подождите сброса")
            lines = [l for l in msg.splitlines() if "error" in l.lower()]
            raise RuntimeError("Codex: " + (lines[-1] if lines else msg[-400:] or f"код выхода {proc.returncode}"))
        return text

    async def _gen_compat(self, system: str, user_msg: str, images: list[Path]) -> str:
        """Своя модель на OpenAI-совместимом сервере (LM Studio, Ollama…) через chat/completions."""
        import openai
        cfg = self.cfg
        url = str(cfg.get("compat_base_url", "")).strip().rstrip("/")
        sig = (url, cfg.get("compat_api_key", ""))
        if getattr(self, "_compat_sig", None) != sig:
            self._compat_client, self._compat_sig = compat_client(cfg, asynchronous=True), sig
        content = chat_content(user_msg, images)   # картинки понимают только модели с vision
        model = str(cfg.get("compat_model", "")).strip()
        try:
            resp = await self._compat_client.with_options(
                timeout=float(cfg.get("claude_timeout_sec", 120))).chat.completions.create(
                model=model, messages=[{"role": "system", "content": system},
                                       {"role": "user", "content": content}])
        except openai.APIConnectionError:
            raise RuntimeError(compat_connection_hint(url))
        except openai.APITimeoutError:
            raise RuntimeError("Модель не ответила вовремя — увеличьте «Таймаут ответа» или возьмите модель поменьше")
        except openai.AuthenticationError:
            raise RuntimeError("Сервер требует API-ключ (или ключ не подходит)")
        except openai.NotFoundError:
            raise RuntimeError(f"Модель {model} не найдена или не загружена — «Проверить подключение» в «Настройках»")
        except openai.APIStatusError as e:
            low = str(e.message).lower()
            if "context" in low and any(w in low for w in ("length", "window", "overflow", "exceed", "too long")):
                raise RuntimeError("Промпт не помещается в контекст модели — увеличьте длину контекста "
                                   "(LM Studio: настройки модели → Context Length, нужно 16–32 тыс. токенов и больше) "
                                   "или сократите промпт")
            raise RuntimeError(f"Ошибка сервера ({e.status_code}): {e.message}")
        u = resp.usage
        if u:
            self.log.info("Своя модель %s: вход %s ток., выход %s ток.", model, u.prompt_tokens, u.completion_tokens)
        text = (resp.choices[0].message.content or "") if resp.choices else ""
        return strip_reasoning(text)

    async def _gen_zai(self, system: str, user_msg: str, images: list[Path]) -> str:
        """Z.ai: бесплатные GLM. Запросы всех профилей с одним ключом — по очереди, занятость — пауза и повтор."""
        import openai
        cfg = self.cfg
        key = zai_key(cfg)
        if not key:
            raise RuntimeError("Не указан ключ Z.ai — «Настройки» → «Нейросеть»")
        if getattr(self, "_zai_client_key", None) != key:
            self._zai_client, self._zai_client_key = zai_client(key, asynchronous=True), key
        # Попытки по порядку: пост с картинками — сперва модели, которая их видит; если её отключили —
        # текстовой по одному тексту. Дальше — выбранная текстовая и запасные бесплатные.
        attempts = [(m, user_msg) for m in zai_models_order(str(cfg.get("zai_model", "")).strip() or ZAI_MODELS[0])]
        if images and ZAI_VISION_MODEL not in _zai_gone:
            attempts.insert(0, (ZAI_VISION_MODEL, chat_content(user_msg, images)))
        lock = zai_lock(key)
        if not lock.acquire(blocking=False):
            self.log.info("Z.ai: жду, пока закончится запрос другого аккаунта (бесплатно — по одному за раз)")
            while not lock.acquire(blocking=False):   # не to_thread: при отмене задачи замок не повиснет
                await asyncio.sleep(0.3)
        try:
            (model, content), resp, delays = attempts.pop(0), None, list(ZAI_RETRY_DELAYS)
            while resp is None:
                try:
                    resp = await self._zai_client.with_options(
                        timeout=float(cfg.get("claude_timeout_sec", 120))).chat.completions.create(
                        model=model, messages=[{"role": "system", "content": system},
                                               {"role": "user", "content": content}],
                        extra_body=zai_extra(model))
                    continue
                except openai.AuthenticationError:
                    raise RuntimeError(ZAI_BAD_KEY)
                except openai.APITimeoutError:   # до APIConnectionError: это её подкласс
                    raise RuntimeError("Z.ai не ответил вовремя — увеличьте «Таймаут ответа» в «Настройках»")
                except openai.APIConnectionError:
                    why = "нет связи"
                except openai.APIStatusError as e:
                    code, msg = zai_error(e)
                    if code == "1211" and attempts:   # модель отключили — берём следующую
                        _zai_gone.add(model)
                        nxt, content = attempts.pop(0)
                        self.log.warning("Z.ai больше не знает модель %s — %s", model,
                                         f"пишу по тексту поста, без картинок ({nxt})" if model == ZAI_VISION_MODEL
                                         else f"перехожу на {nxt}. Выберите её в «Настройках», "
                                              "чтобы не видеть это сообщение")
                        model = nxt
                        continue
                    if zai_thinking_rejected(model, e.status_code, msg):
                        continue
                    if not zai_busy(e.status_code, code):
                        raise RuntimeError(zai_error_text(e.status_code, code, msg, model))
                    why = msg
                if not delays:
                    raise RuntimeError(f"Z.ai перегружен или недоступен ({why}) — попробуйте позже")
                d = delays.pop(0)
                self.log.info("Z.ai занят (%s) — повторю через %s с", why, d)
                await asyncio.sleep(d)
        finally:
            lock.release()
        u = resp.usage
        if u:
            self.log.info("Z.ai %s: вход %s ток., выход %s ток.", model, u.prompt_tokens, u.completion_tokens)
        text = (resp.choices[0].message.content or "") if resp.choices else ""
        return strip_reasoning(text)

    async def _gen_openai_api(self, system: str, user_msg: str, images: list[Path]) -> str:
        import openai
        cfg = self.cfg
        key = openai_key(cfg)
        if self._openai_client is None or self._openai_client_key != key:
            self._openai_client = openai.AsyncOpenAI(api_key=key)
            self._openai_client_key = key
        if images:
            user_msg += "\n\nК посту приложены картинки — учти, что на них. Выведи только сам комментарий."
        content = [{"type": "input_text", "text": user_msg}]
        for img in images:
            mime = mimetypes.guess_type(img.name)[0] or "image/jpeg"
            content.append({"type": "input_image",
                            "image_url": f"data:{mime};base64,{base64.b64encode(img.read_bytes()).decode()}"})
        model = cfg.get("openai_api_model") or OPENAI_API_DEFAULT
        try:
            resp = await self._openai_client.with_options(
                timeout=float(cfg.get("claude_timeout_sec", 120))).responses.create(
                model=model, instructions=system, input=[{"role": "user", "content": content}])
        except openai.AuthenticationError:
            raise RuntimeError("Ключ OpenAI не подходит — проверьте его в «Настройках»")
        except openai.RateLimitError as e:
            raise RuntimeError(f"OpenAI: лимит или нет средств на балансе — {e.message}")
        except openai.NotFoundError:
            raise RuntimeError(f"Модель {model} недоступна — выберите другую в «Настройках»")
        except openai.APITimeoutError:
            raise RuntimeError("OpenAI API не ответил вовремя")
        except openai.APIConnectionError:
            raise RuntimeError("Нет связи с OpenAI API — проверьте интернет")
        except openai.APIStatusError as e:
            raise RuntimeError(f"Ошибка OpenAI API ({e.status_code}): {e.message}")
        u = resp.usage
        if u:
            cached = getattr(u.input_tokens_details, "cached_tokens", 0) if u.input_tokens_details else 0
            self.log.info("OpenAI %s: вход %s ток. (из кэша %s), выход %s ток.", model,
                     u.input_tokens, cached, u.output_tokens)
        return (resp.output_text or "").strip()

    async def _gen_api(self, system: str, user_msg: str, images: list[Path]) -> str:
        import anthropic
        cfg = self.cfg
        key = api_key(cfg)
        if self._api_client is None or self._api_client_key != key:
            self._api_client = anthropic.AsyncAnthropic(api_key=key)
            self._api_client_key = key
        content = []
        for img in images:
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": mimetypes.guess_type(img.name)[0] or "image/jpeg",
                "data": base64.standard_b64encode(img.read_bytes()).decode()}})
        if images:
            user_msg += "\n\nК посту приложены картинки (выше) — учти, что на них. Выведи только сам комментарий."
        content.append({"type": "text", "text": user_msg})
        model = cfg.get("api_model", API_MODELS[0])
        kw = dict(
            model=model, max_tokens=16000,
            # Промпт большой и одинаковый — кэшируем, повторные запросы в разы дешевле
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": content}],
        )
        client = self._api_client.with_options(timeout=float(cfg.get("claude_timeout_sec", 120)))
        try:
            if model.startswith("claude-haiku"):
                resp = await client.messages.create(**kw)
            else:
                kw["output_config"] = {"effort": "medium"}
                try:
                    # Если фильтр модели откажет, API сам повторит запрос на подходящей модели
                    resp = await client.beta.messages.create(
                        **kw, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
                except anthropic.BadRequestError as e:
                    if "fallback" not in str(e.message).lower():
                        raise
                    resp = await client.messages.create(**kw)
        except anthropic.AuthenticationError:
            raise RuntimeError("API-ключ не подходит — проверьте его в «Настройках»")
        except anthropic.PermissionDeniedError as e:
            raise RuntimeError(f"Нет доступа к модели {model}: {e.message}")
        except anthropic.RateLimitError:
            raise RuntimeError("Слишком много запросов к API — попробуйте чуть позже")
        except anthropic.BadRequestError as e:
            raise RuntimeError(f"API отклонил запрос: {e.message}")
        except anthropic.APITimeoutError:
            raise RuntimeError("API не ответил вовремя")
        except anthropic.APIConnectionError:
            raise RuntimeError("Нет связи с API Anthropic — проверьте интернет")
        except anthropic.APIStatusError as e:
            raise RuntimeError(f"Ошибка API ({e.status_code}): {e.message}")

        u = resp.usage
        self.log.info("API %s: вход %s ток. (из кэша %s), выход %s ток.", resp.model,
                 u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0),
                 u.cache_read_input_tokens or 0, u.output_tokens)
        if resp.stop_reason == "refusal":
            self.log.info("Модель отказалась отвечать на этот пост")
            return ""
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    async def _with_flood_wait(self, call):
        """call() — запрос к Telegram. Попросил подождать до 5 минут (FloodWait или медленный
        режим группы) — ждём и повторяем один раз; дольше — ошибка уходит наверх."""
        try:
            return await call()
        except (errors.FloodWaitError, errors.SlowModeWaitError) as e:
            if e.seconds > 300:
                raise
            self.log.warning("%s %s сек — подожду и повторю",
                             "В группе обсуждения медленный режим:" if isinstance(e, errors.SlowModeWaitError)
                             else "Telegram просит подождать", e.seconds)
            await asyncio.sleep(e.seconds + 1)
            return await call()

    def _send_once(self, p: Pending):
        file = str(p.image) if p.image else None
        if p.reply_peer:   # группа обсуждения уже известна из проверки прав
            return self.client.send_message(p.reply_peer, p.comment, reply_to=p.reply_to, file=file)
        return self.client.send_message(p.chat_id, p.comment, comment_to=p.post_id, file=file)

    async def _send(self, p: Pending) -> bool:
        if p.image and len(p.comment) > CAPTION_LIMIT and p.plain_ok:
            self.log.info("Пост #%s: комментарий длиннее %d символов и в подпись к картинке не помещается — "
                          "публикую без картинки", p.post_id, CAPTION_LIMIT)
            p.image = None
        if p.reply_peer and time.monotonic() - p.thread_at > 10:
            # Пост ждал в очереди: за это время комментарии могли закрыть. Без запомненной группы
            # отправка заново спросит у Telegram обсуждение поста и, если его уже нет, получит отказ
            p.reply_peer = None
        started = time.perf_counter()
        try:
            try:
                sent = await self._with_flood_wait(lambda: self._send_once(p))
            except MEDIA_FORBIDDEN:
                if not p.image:
                    raise
                self.log.warning("Пост #%s: в обсуждении нельзя отправлять картинки — публикую без неё",
                                 p.post_id)
                p.image = None
                sent = await self._with_flood_wait(lambda: self._send_once(p))
            if p.reply_peer and getattr(sent.reply_to, "reply_to_msg_id", None) != p.reply_to:
                # Копию поста в группе удалили (комментарии закрыли) уже после проверки. Telegram
                # не отказывает, а публикует сообщение просто в группе — без поста оно бессмысленно
                try:
                    await self.client.delete_messages(sent.chat_id, [sent.id])
                except Exception as e:
                    self.log.error("Пост #%s: комментарий ушёл в группу без привязки к посту, "
                                   "удалить его не удалось: %s", p.post_id, e)
                raise CommentsClosedError
        except errors.ChatSendPlainForbiddenError as e:
            p.plain_forbidden = True
            p.error = send_error_text(e)
        except errors.SlowModeWaitError as e:
            p.error = f"В группе обсуждения медленный режим: писать можно через {e.seconds} сек"
        except errors.FloodWaitError as e:
            p.error = f"Telegram ограничил отправку на {e.seconds} сек"
        except MEDIA_FORBIDDEN:
            p.error = "В группе обсуждения запрещено отправлять картинки"
        except Exception as e:
            p.error = send_error_text(e)
        else:
            p.sent_chat, p.sent_id = sent.chat_id, sent.id
            self.log.info("✅ Комментарий опубликован под #%s за %.1f сек (картинка: %s)",
                          p.post_id, time.perf_counter() - started, p.image.name if p.image else "нет")
            self.done_posts.add(p.post_key)
            self._report_sent(p)
            with self.done_file.open("a") as f:
                f.write(p.post_key + "\n")
            self._emit("posted")
            return True
        self.log.error("Пост #%s: %s", p.post_id, p.error)
        return False

    def _report_sent(self, p: Pending):
        # Сравниваем с выданным программой, а не с p.comment: черновик из окна (save_draft)
        # попадает в p.comment ещё до публикации
        if not p.generated:   # нейросеть не ответила или ответила SKIP — текст написал человек
            source = "вручную"
        else:
            source = p.source + (" + правка вручную" if p.comment.strip() != p.generated.strip() else "")
        rec = {"type": "sent", "id": f"{p.sent_chat}:{p.sent_id}",
               "time": datetime.now().isoformat(timespec="seconds"),
               "profile": self.cfg["id"], "profile_name": self.cfg["name"], "account": self.me_name,
               "channel": p.channel or str(p.chat_id), "chat_id": p.chat_id, "post_id": p.post_id,
               "post_text": p.post_text[:1000], "comment": p.comment, "source": source,
               "image": p.image.name if p.image else "",
               "link": post_link(p.channel, p.chat_id, p.post_id, p.sent_id)}
        self._report(rec)

    def _report(self, rec: dict):
        try:
            report_append(rec)
        except OSError as e:   # отчёт не должен мешать работе
            self.log.warning("Не удалось записать отчёт: %s", e)
            return
        self._emit("report")

    def _cleanup(self, p: Pending):
        if p.post_images:
            shutil.rmtree(p.post_images[0].parent, ignore_errors=True)

    # --- действия из окна над постом в очереди ---

    def publish(self, key: str, text: str, image: Path | None):
        async def go():
            p = self.pending.get(key)
            if not p or p.busy:
                return
            p.comment, p.image, p.busy, p.error = text.strip(), image, True, ""
            await self._publish_pending(p)
        self._submit(go())

    def schedule(self, key: str, text: str, image: Path | None, seconds: float):
        """Подтверждено человеком: опубликовать через seconds. Если таймер уже идёт — переназначить."""
        async def go():
            p = self.pending.get(key)
            if not p or p.busy:
                return
            running = bool(p.publish_at)   # таймер уже ждёт в _wait_schedule — второй не нужен
            p.comment, p.image, p.error = text.strip(), image, ""
            p.publish_at, p.user_timer = time.time() + seconds, True
            self.log.info("Пост #%s: публикация назначена на %s", p.post_id,
                          time.strftime("%H:%M:%S", time.localtime(p.publish_at)))
            self._emit("pending_update", p)
            if not running and await self._wait_schedule(p):
                await self._publish_pending(p)
        self._submit(go())

    def postpone(self, key: str, seconds: float):
        """Добавить seconds ко времени автопубликации."""
        async def go():
            p = self.pending.get(key)
            if not p or not p.publish_at:   # уже публикуется или таймера нет
                return
            p.publish_at = max(p.publish_at, time.time()) + seconds
            self.log.info("Пост #%s: публикация отложена, теперь в %s", p.post_id,
                          time.strftime("%H:%M:%S", time.localtime(p.publish_at)))
            self._emit("pending_update", p)
        self._submit(go())

    def hold_scheduled(self):
        """Режим сменили на ручное подтверждение — ничего не публиковать самим."""
        async def go():
            held = [p for p in self.pending.values() if p.publish_at and not p.user_timer]
            for p in held:
                p.publish_at = 0
                self._emit("pending_update", p)
            if held:
                self.log.info("Ручной режим: сняты с таймера и ждут решения комментариев — %d", len(held))
        self._submit(go())

    def regenerate(self, key: str, wish: str = ""):
        async def go():
            p = self.pending.get(key)
            if not p or p.busy:
                return
            p.busy, p.error = True, ""
            self._emit("pending_update", p)
            try:
                text = await self._generate(p.post_text, p.post_images, wish, current=p.comment)
                if text:
                    p.comment = p.generated = text
                    p.source = self.source_name()
                else:
                    p.error = "Модель ответила SKIP (тяжёлая тема)"
            except Exception as e:
                p.error = self._ai_error(e)
                self.log.error("%s", p.error)
            p.busy = False
            self._emit("pending_update", p)
        self._submit(go())

    def skip(self, key: str):
        async def go():
            p = self.pending.get(key)
            if p and not p.busy:
                self.log.info("Пост #%s: публикация отменена" if p.publish_at else "Пост #%s пропущен вручную",
                              p.post_id)
                self._finish(p, "skipped")
        self._submit(go())

    def _finish(self, p: Pending, result: str):
        self.pending.pop(p.key, None)
        self._cleanup(p)
        self._emit("pending_done", (p.key, result))
