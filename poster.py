#!/usr/bin/env python3
"""Публикатор постов в Telegram-канал через Bot API.

Команды:
  python poster.py --check          проверить бота и канал
  python poster.py --list           показать очередь
  python poster.py --dry-run        показать, что будет отправлено (без отправки)
  python poster.py --post <id>      отправить конкретный пост
  python poster.py --run            отправить все просроченные посты
  python poster.py --loop 300       работать постоянно, проверяя очередь раз в 300 секунд

Токен: переменная TG_BOT_TOKEN или bot_token в config.json.
Канал: переменная TG_CHANNEL или channel в config.json.
"""

import argparse
import json
import mimetypes
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = Path(__file__).resolve().parent
QUEUE = BASE / "queue.json"
CONFIG = BASE / "config.json"
LOG = BASE / "posted.log"
API = "https://api.telegram.org/bot{token}/{method}"
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
TELEGRAM_HOST = "api.telegram.org"
# Резервные IP: основной адрес api.telegram.org может быть недоступен из РФ.
# Переопределить: переменная окружения TG_API_IP.
FALLBACK_IPS = ["149.154.167.220"]


def log(message: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def load_config() -> dict:
    if CONFIG.exists():
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    return {}


def load_queue() -> list:
    if not QUEUE.exists():
        return []
    return json.loads(QUEUE.read_text(encoding="utf-8"))


def save_queue(items: list) -> None:
    QUEUE.write_text(
        json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def read_env_file() -> dict:
    path = BASE / ".env"
    if not path.exists():
        return {}
    data = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def get_token(cfg: dict) -> str:
    token = (
        os.environ.get("TG_BOT_TOKEN")
        or os.environ.get("BOT_TOKEN")
        or cfg.get("bot_token")
        or read_env_file().get("TG_BOT_TOKEN")
    )
    if not token:
        sys.exit(
            "Нет токена. Задай TG_BOT_TOKEN, положи его в bot/.env "
            "или запусти bootstrap.cmd."
        )
    return token


def get_channel(cfg: dict) -> str:
    candidates = (
        os.environ.get("TG_CHANNEL"),
        cfg.get("channel"),
        read_env_file().get("TG_CHANNEL"),
    )
    for channel in candidates:
        if channel and channel.strip() not in ("", "@"):
            return channel.strip()
    sys.exit(
        "Нет канала. Задай TG_CHANNEL или channel в config.json "
        "(например, @ai_dlya_ludei)."
    )


def multipart(fields: dict, files: dict):
    boundary = "----dsh" + uuid.uuid4().hex
    chunks = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for name, (filename, data, ctype) in files.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n"
            ).encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _make_request(url: str, body: bytes, ctype: str) -> Request:
    return Request(url, data=body, headers={"Content-Type": ctype})


def _read_payload(request: Request) -> dict:
    try:
        with urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            raise RuntimeError(f"HTTP {exc.code}: {exc.reason}")


def _with_ip(ip: str, factory):
    """Подменяет DNS только для api.telegram.org, сохраняя SNI и проверку сертификата."""
    original = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host == TELEGRAM_HOST:
            return original(ip, port, *args, **kwargs)
        return original(host, port, *args, **kwargs)

    socket.getaddrinfo = fake
    try:
        return _read_payload(factory())
    finally:
        socket.getaddrinfo = original


_preferred_ip = None
_ip_checked = False


def _choose_ip():
    """Один раз проверяет, доступен ли api.telegram.org напрямую."""
    global _preferred_ip, _ip_checked
    if _ip_checked:
        return _preferred_ip
    _ip_checked = True

    override = os.environ.get("TG_API_IP")
    if override:
        _preferred_ip = override
        log(f"Использую TG_API_IP={override}.")
        return override

    try:
        with socket.create_connection((TELEGRAM_HOST, 443), timeout=2):
            return None
    except OSError:
        pass

    for ip in FALLBACK_IPS:
        try:
            with socket.create_connection((ip, 443), timeout=2):
                _preferred_ip = ip
                log(f"api.telegram.org недоступен напрямую, использую IP {ip}.")
                return ip
        except OSError:
            continue
    return None


def api(token: str, method: str, fields: dict = None, files: dict = None):
    url = API.format(token=token, method=method)
    if files:
        body, ctype = multipart(fields or {}, files)
    else:
        body = json.dumps(fields or {}).encode("utf-8")
        ctype = "application/json"

    def make_request():
        return _make_request(url, body, ctype)

    ip = _choose_ip()
    payload = None
    errors = []

    if ip:
        try:
            payload = _with_ip(ip, make_request)
        except (URLError, OSError) as exc:
            errors.append(f"{ip}: {exc}")
    else:
        try:
            payload = _read_payload(make_request())
        except (URLError, OSError) as exc:
            errors.append(str(exc))

    if payload is None:
        for candidate in FALLBACK_IPS:
            if candidate == ip:
                continue
            try:
                payload = _with_ip(candidate, make_request)
                _preferred_ip = candidate
                log(f"Использую резервный IP {candidate}.")
                break
            except Exception as inner:  # noqa: BLE001
                errors.append(f"{candidate}: {inner}")

    if payload is None:
        raise RuntimeError("Сеть недоступна. " + " | ".join(errors))

    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram вернул ok=false"))
    return payload["result"]


def check(token: str, channel: str) -> None:
    me = api(token, "getMe")
    log(f"Бот: @{me.get('username')} ({me.get('first_name')})")
    chat = api(token, "getChat", {"chat_id": channel})
    log(
        f"Канал: {chat.get('title')} · @{chat.get('username')} · id={chat.get('id')}"
    )
    log("Проверка пройдена. Если при отправке будет ошибка прав — добавь бота админом.")


def parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def is_due(item: dict, now: datetime) -> bool:
    value = item.get("scheduled_at")
    return not value or parse_dt(value) <= now


def send_item(token: str, channel: str, item: dict) -> dict:
    caption = item.get("caption", "")
    kind = item.get("type", "text")

    if kind == "poll":
        question = (item.get("question") or "").strip()
        options = item.get("options") or []
        if not question:
            raise RuntimeError("У опроса нет question")
        if not 2 <= len(options) <= 10:
            raise RuntimeError("В опросе должно быть от 2 до 10 вариантов")
        if any(not (1 <= len(option) <= 100) for option in options):
            raise RuntimeError("Каждый вариант опроса — от 1 до 100 символов")
        return api(
            token,
            "sendPoll",
            {
                "chat_id": channel,
                "question": question,
                "options": options,
                "is_anonymous": item.get("is_anonymous", True),
                "allows_multiple_answers": item.get("multiple", False),
            },
        )

    if kind == "photo":
        if len(caption) > CAPTION_LIMIT:
            raise RuntimeError(
                f"Подпись {len(caption)} символов, лимит {CAPTION_LIMIT}"
            )
        path = (BASE / item["image"]).resolve()
        if not path.exists():
            raise RuntimeError(f"Нет файла: {path}")
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "image/png"
        result = api(
            token,
            "sendPhoto",
            {"chat_id": channel, "caption": caption, "parse_mode": "HTML"},
            {"photo": (path.name, data, ctype)},
        )
    else:
        if len(caption) > TEXT_LIMIT:
            raise RuntimeError(f"Текст {len(caption)} символов, лимит {TEXT_LIMIT}")
        result = api(
            token,
            "sendMessage",
            {
                "chat_id": channel,
                "text": caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    if item.get("pin") and result.get("message_id"):
        try:
            api(
                token,
                "pinChatMessage",
                {
                    "chat_id": channel,
                    "message_id": result["message_id"],
                    "disable_notification": True,
                },
            )
            log(f"Закреплено: {item.get('id')}")
        except Exception as exc:  # noqa: BLE001
            log(f"Пост отправлен, но закрепить не удалось: {exc}")
    return result


def show_list(items: list) -> None:
    if not items:
        print("Очередь пуста.")
        return
    for item in items:
        first = (item.get("caption") or item.get("question") or "").split("\n")[0][:70]
        print(
            f"{item.get('id'):<28} {item.get('status', '?'):<10} "
            f"{item.get('scheduled_at', '—'):<25} {first}"
        )


def dry_run(items: list) -> None:
    now = datetime.now(timezone.utc)
    pending = [x for x in items if x.get("status", "pending") == "pending"]
    if not pending:
        print("Нет постов в статусе pending.")
        return
    for item in pending:
        due = "пора" if is_due(item, now) else "ждёт"
        kind = item.get("type", "text")
        print(f"\n--- {item.get('id')} [{kind}] {due} ---")
        if kind == "poll":
            print(f"Вопрос: {item.get('question', '')}")
            for option in item.get("options", []):
                print(f"  • {option}")
            continue
        size = len(item.get("caption", ""))
        if kind == "photo":
            path = (BASE / item.get("image", "")).resolve()
            print(f"Файл: {'ок' if path.exists() else 'НЕТ'} ({path})")
        limit = CAPTION_LIMIT if kind == "photo" else TEXT_LIMIT
        print(f"Символов: {size} / {limit}")
        print(item.get("caption", "")[:500])


def mark_posted(item: dict, result: dict) -> None:
    item["status"] = "posted"
    item["posted_at"] = datetime.now(timezone.utc).isoformat()
    item["message_id"] = result.get("message_id")


def run(token: str, channel: str, items: list, only_id: str = None) -> int:
    now = datetime.now(timezone.utc)
    sent = 0
    for item in items:
        if only_id and item.get("id") != only_id:
            continue
        if not only_id and item.get("status", "pending") != "pending":
            continue
        if not only_id and not is_due(item, now):
            continue
        try:
            result = send_item(token, channel, item)
            mark_posted(item, result)
            sent += 1
            log(f"Отправлено: {item.get('id')} (message_id={result.get('message_id')})")
        except Exception as exc:  # noqa: BLE001
            item["last_error"] = str(exc)
            log(f"Ошибка {item.get('id')}: {exc}")
        finally:
            save_queue(items)
    if not sent:
        log("Нечего отправлять.")
    return sent


def main() -> None:
    parser = argparse.ArgumentParser(description="Публикатор постов в Telegram-канал")
    parser.add_argument("--check", action="store_true", help="проверить бота и канал")
    parser.add_argument("--list", action="store_true", help="показать очередь")
    parser.add_argument("--dry-run", action="store_true", help="показать без отправки")
    parser.add_argument("--post", metavar="ID", help="отправить конкретный пост")
    parser.add_argument("--run", action="store_true", help="отправить просроченные")
    parser.add_argument("--loop", type=int, metavar="SECONDS", help="работать постоянно")
    args = parser.parse_args()

    cfg = load_config()
    items = load_queue()

    if args.list:
        show_list(items)
        return
    if args.dry_run:
        dry_run(items)
        return

    token = get_token(cfg)
    channel = get_channel(cfg)

    if args.check:
        check(token, channel)
        return
    if args.post:
        run(token, channel, items, only_id=args.post)
        return
    if args.run:
        run(token, channel, items)
        return
    if args.loop:
        log(f"Запуск в цикле, интервал {args.loop} сек.")
        try:
            while True:
                items = load_queue()
                run(token, channel, items)
                time.sleep(args.loop)
        except KeyboardInterrupt:
            log("Остановлено.")
        return

    parser.print_help()


if __name__ == "__main__":
    main()
