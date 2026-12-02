"""
Telegram-бот із графіками відключень (ГПВ) «Волиньобленерго» та «Рівнеобленерго».

Запускається в GitHub Actions (приблизно раз на 5 хвилин) або постійно на сервері (--loop).
Кожен запуск:
  1. обробляє повідомлення й кнопки, які надійшли боту (вибір області й черги, запит графіка);
  2. бере графіки на сьогодні й завтра:
       • Волинь — з офіційного архіву «Волиньобленерго» (картинка, години розпізнаються);
       • Рівненщина — з таблиці на сайті «Рівнеобленерго»;
  3. кожному користувачу, у якого змінився графік його черги (або з'явився графік
     на новий день), надсилає години без світла.

Налаштування (GitHub → Settings → Secrets and variables → Actions):
  TELEGRAM_BOT_TOKEN  (secret)   токен від @BotFather
  TELEGRAM_CHAT_ID    (secret)   chat id тих, кому можна користуватися ботом (через кому).
                                 Якщо PUBLIC=true — необов'язково.
  PUBLIC              (variable) "true" — ботом може користуватися будь-хто, хто напише /start
  MAX_USERS           (variable) необов'язково: максимум користувачів (типово 100)
  QUEUE               (variable) необов'язково: черга Волині за замовчуванням для TELEGRAM_CHAT_ID
  NOTIFY_ALL          (variable) "true" — писати про будь-яку нову редакцію графіка

Файл стану (state.json) зашифровано ключем, похідним від токена бота, тож chat id
користувачів у публічному репозиторії ніхто не прочитає.
"""

import base64
import hashlib
import io
import json
import os
import re
import sys
from html.parser import HTMLParser
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from PIL import Image

API = "https://api-voe-poweron.inneti.net"
KYIV = ZoneInfo("Europe/Kyiv")
STATE_FILE = Path(os.environ.get("STATE_FILE") or Path(__file__).with_name("state.json"))
SUBQUEUES = [f"{q}.{s}" for q in range(1, 7) for s in (1, 2)]  # 1.1 … 6.2

# Кольори клітинок на картинці «Волиньобленерго»
COLOR_ON = (185, 200, 215)   # є світло
COLOR_OFF = (68, 110, 155)   # немає світла
TOLERANCE = 30

PARSER_VERSION = 2  # якщо зміниться, графіки, які не вдалося прочитати, перечитаються
LOOKUP_URL = "https://energy.volyn.ua/spozhyvacham/perervy-u-elektropostachanni/cherga/"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (svitlo-notifier; github actions)",
    "Accept": "application/json",
}


def log(*args):
    print(*args, flush=True)


def http(method, url, attempts=4, **kw):
    """Запит із повторними спробами: мережа, Telegram чи сайт обленерго іноді коротко збоять."""
    import time
    for i in range(attempts):
        try:
            r = requests.request(method, url, **kw)
            if r.status_code < 500 and r.status_code != 429:
                return r
            log(f"Сервер відповів {r.status_code}, спроба {i + 1}/{attempts}")
        except (requests.ConnectionError, requests.Timeout) as e:
            log(f"Мережева помилка ({type(e).__name__}), спроба {i + 1}/{attempts}")
            if i == attempts - 1:
                raise
        time.sleep(3 * (i + 1))
    return r


# ---------------------------------------------------------------- дані з API

def fetch_revisions(day_from, day_to):
    """Усі редакції графіків між двома датами (включно)."""
    after = day_from.strftime("%Y-%m-%dT00:00:00")
    before = (day_to + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
    items = []
    for page in range(1, 6):
        r = http(
            "GET",
            f"{API}/api/archive_gpv_graphs",
            params={"page": page, "dateGraph[after]": after, "dateGraph[before]": before},
            headers=HEADERS,
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict):
            data = data.get("hydra:member") or data.get("member") or data.get("items") or []
        if not data:
            break
        items.extend(data)
        if len(data) < 30:
            break
    return items


def parse_dt(value):
    # API віддає київський час, хоч і позначає його як UTC (+00:00),
    # тому позначку часового поясу відкидаємо.
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.replace(tzinfo=KYIV)


def image_url(item):
    for key in ("imageUrl", "imageMobileUrl"):
        v = item.get(key)
        if isinstance(v, dict):
            v = v.get("contentUrl")
        if isinstance(v, str) and v:
            return v if v.startswith("http") else API + v
    return None


def latest_per_day(items, wanted_days):
    """{дата: найновіша редакція} лише для потрібних днів."""
    best = {}
    for it in items:
        try:
            day = parse_dt(it["dateGraph"]).date()
            created = parse_dt(it.get("dateCreate") or it["dateGraph"])
        except (KeyError, ValueError):
            continue
        if day not in wanted_days or not image_url(it):
            continue
        if day not in best or created > best[day][0]:
            best[day] = (created, it)
    return {d: v[1] for d, v in best.items()}


# ---------------------------------------------------------- розбір картинки

def classify(px):
    def close(c):
        return all(abs(a - b) <= TOLERANCE for a, b in zip(px, c))
    if close(COLOR_ON):
        return "on"
    if close(COLOR_OFF):
        return "off"
    return None


def parse_image(png_bytes):
    """
    Повертає {"1.1": [True, False, ...48 значень], ...}, де True = немає світла
    в цю пів години. Якщо картинка має неочікуваний вигляд — None.
    """
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = img.size
    px = img.load()

    # 1. Горизонтальні смуги, де більшість пікселів — кольори таблиці
    step = 2
    is_row = []
    for y in range(h):
        hits = sum(1 for x in range(0, w, step) if classify(px[x, y]))
        is_row.append(hits > 0.3 * (w / step))
    bands, start = [], None
    for y, flag in enumerate(is_row + [False]):
        if flag and start is None:
            start = y
        elif not flag and start is not None:
            if y - start >= 6:
                bands.append((start, y - 1))
            start = None

    def cells_in_row(y):
        segs, s = [], None
        for x in range(w + 1):
            ok = x < w and classify(px[x, y]) is not None
            if ok and s is None:
                s = x
            elif not ok and s is not None:
                if x - s >= 4:
                    segs.append((s, x - 1))
                s = None
        # Якщо дві сусідні клітинки злиплися, ділимо їх за типовою шириною
        if len(segs) >= 12:
            widths = sorted(b - a for a, b in segs[-24:])
            m = widths[len(widths) // 2] or 1
            # вузькі смужки — це розмиті лінії між клітинками, а не клітинки
            segs = [(a, b) for a, b in segs if (b - a) >= 0.5 * m]
            fixed = []
            for a, b in segs:
                n = round((b - a) / m) if (b - a) > 1.6 * m else 1
                step_w = (b - a + 1) / n
                fixed += [(int(a + k * step_w), int(a + (k + 1) * step_w) - 1) for k in range(n)]
            segs = fixed
        return segs

    # Лишаємо тільки рядки основних таблиць (у них ≥ 24 клітинки).
    # Так відкидаються маленька таблиця «Загальна тривалість», легенда тощо.
    rows = [
        (y0, y1) for y0, y1 in bands
        if max(len(cells_in_row(y0 + (y1 - y0) * k // 4)) for k in (1, 2, 3)) >= 24
    ]
    if len(rows) < 4:
        log(f"Розбір картинки: знайдено лише {len(rows)} рядків таблиці")
        return None

    # Якщо два рядки злиплися (розмита біла лінія), ділимо їх навпіл
    heights = sorted(y1 - y0 for y0, y1 in rows)
    m = heights[len(heights) // 2]
    split = []
    for y0, y1 in rows:
        n = max(1, round((y1 - y0) / m)) if (y1 - y0) > 1.6 * m else 1
        step_h = (y1 - y0 + 1) / n
        for k in range(n):
            split.append((int(y0 + k * step_h), int(y0 + (k + 1) * step_h) - 1))

    # Ділимо на дві таблиці за великим проміжком між ними
    gaps = [split[i + 1][0] - split[i][1] for i in range(len(split) - 1)]
    g = sorted(gaps)[len(gaps) // 2]
    tables, cur = [], [split[0]]
    for i, gap in enumerate(gaps):
        if gap > 3 * g + 3:
            tables.append(cur)
            cur = []
        cur.append(split[i + 1])
    tables.append(cur)
    tables = [t for t in tables if len(t) >= 13]
    if len(split) == 26 and [len(t) for t in tables] != [13, 13]:
        tables = [split[:13], split[13:]]
    if len(tables) != 2 or any(len(t) != 13 for t in tables):
        log(f"Розбір картинки: очікували 2 таблиці по 13 рядків, маємо {[len(t) for t in tables]}")
        return None

    data_rows = []
    for t in tables:
        for y0, y1 in t[1:]:  # перший рядок — заголовок з годинами
            yc = (y0 + y1) // 2
            segs = cells_in_row(yc)
            if len(segs) < 24:
                log("Розбір картинки: у рядку менше 24 клітинок")
                return None
            data_rows.append((y0, y1, segs[-24:]))

    result = {q: [] for q in SUBQUEUES}
    for half in (0, 1):
        for i, q in enumerate(SUBQUEUES):
            y0, y1, segs = data_rows[half * 12 + i]
            yc = (y0 + y1) // 2
            for x0, x1 in segs:
                state = classify(px[(x0 + x1) // 2, yc])
                if state is None:
                    log(f"Розбір картинки: невідомий колір у рядку {q}")
                    return None
                result[q].append(state == "off")
    return result


def intervals(slots):
    """[True, True, False, ...] → ["00:00–01:00", ...]"""
    out, start = [], None
    for i, off in enumerate(slots + [False]):
        if off and start is None:
            start = i
        elif not off and start is not None:
            out.append(f"{start // 2:02d}:{start % 2 * 30:02d}–{i // 2:02d}:{i % 2 * 30:02d}")
            start = None
    return out


def hours_of(intervals_list):
    """["06:00–08:00", "22:00–24:00"] → 4.0"""
    total = 0
    for iv in intervals_list:
        a, b = iv.split("–")
        ma = int(a[:2]) * 60 + int(a[3:])
        mb = int(b[:2]) * 60 + int(b[3:])
        if mb <= ma:
            mb += 24 * 60
        total += mb - ma
    return total / 60


# ============================================================ Волиньобленерго

def volyn_update(store, today):
    """
    Оновлює store {дата: info} для Волині. Повертає (дні з графіком, функція png(day)).
    info = {"rev", "created", "queues": {q: [інтервали]} | None, "parser"}
    """
    days = {today, today + timedelta(days=1)}
    items = fetch_revisions(today, today + timedelta(days=1))
    log(f"Волинь: отримано редакцій графіка: {len(items)}")
    latest = latest_per_day(items, days)
    images = {}

    def png_for(day):
        if day not in images:
            images[day] = http("GET", image_url(latest[day]), headers=HEADERS, timeout=60).content
        return images[day]

    for day in sorted(latest):
        item, key = latest[day], day.isoformat()
        rev = str(item.get("id") or item.get("@id") or item.get("dateCreate"))
        info = store.get(key, {})
        if info.get("rev") != rev or (info.get("queues") is None and info.get("parser") != PARSER_VERSION):
            parsed = parse_image(png_for(day))
            queues = {q: intervals(parsed[q]) for q in SUBQUEUES} if parsed else None
            store[key] = {"rev": rev, "queues": queues, "parser": PARSER_VERSION,
                          "created": parse_dt(item.get("dateCreate") or item["dateGraph"]).isoformat()}
            log(f"Волинь {key}: нова редакція {rev}, години {'прочитано' if queues else 'НЕ прочитано'}")
    return sorted(latest), png_for


# ============================================================ Рівнеобленерго

RIVNE_URL = "https://www.roe.vsei.ua/disconnections/"
TIME_RANGE = re.compile(r"(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})")
DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4})")
UPDATED_RE = re.compile(r"Оновлено:?\s*(\d{2}\.\d{2}\.\d{4})\s+(\d{1,2}:\d{2})")


class _TableParser(HTMLParser):
    """Збирає всі рядки всіх таблиць як списки текстів клітинок."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self._row, self._cell = [], None, None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag in ("br", "p", "div", "li") and self._cell is not None:
            self._cell.append("\n")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        self.text.append(data)
        if self._cell is not None:
            self._cell.append(data)


def parse_rivne_html(html):
    """
    → ({дата: {q: [інтервали] | None}}, час оновлення | None)
    None для черги означає «Очікується» (графік ще не опубліковано).
    """
    p = _TableParser()
    p.feed(html)

    def as_date(cell):
        mt = DATE_RE.search(cell) if len(cell) < 40 else None
        if not mt:
            return None
        d, m, y = mt.groups()
        try:
            return datetime(int(y), int(m), int(d)).date()
        except ValueError:
            return None

    def cell_intervals(cell):
        if "очіку" in cell.lower():
            return None
        return [f"{int(h1):02d}:{m1}–{int(h2):02d}:{m2}".replace("–00:00", "–24:00")
                for h1, m1, h2, m2 in TIME_RANGE.findall(cell)]

    result = {}
    # Звичайний вигляд: рядок = дата, далі 12 клітинок 1.1 … 6.2
    for row in p.rows:
        date_idx = next((i for i, c in enumerate(row) if as_date(c)), None)
        if date_idx is None or len(row) - date_idx - 1 < 12:
            continue
        day = as_date(row[date_idx])
        result[day] = {q: cell_intervals(c) for q, c in zip(SUBQUEUES, row[date_idx + 1:date_idx + 13])}

    # Запасний варіант: таблиця «перевернута» (рядок = підчерга, стовпці = дати)
    if not result:
        header = next((r for r in p.rows if sum(1 for c in r if as_date(c)) >= 1), None)
        if header:
            dates = [as_date(c) for c in header if as_date(c)]
            for row in p.rows:
                q = row[0].strip() if row else ""
                if q in SUBQUEUES and len(row) - 1 >= len(dates):
                    for day, cell in zip(dates, row[-len(dates):]):
                        result.setdefault(day, {})[q] = cell_intervals(cell)
            result = {d: v for d, v in result.items() if len(v) == 12}
    updated = None
    mu = UPDATED_RE.search(" ".join(p.text))
    if mu:
        try:
            updated = datetime.strptime(f"{mu.group(1)} {mu.group(2)}", "%d.%m.%Y %H:%M").replace(tzinfo=KYIV)
        except ValueError:
            pass
    return result, updated


def rivne_update(store, today):
    """Оновлює store {дата: info} для Рівненщини. Повертає (дні з графіком, None)."""
    r = http("GET", RIVNE_URL, timeout=30, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "uk-UA,uk;q=0.9",
    })
    r.raise_for_status()
    r.encoding = r.apparent_encoding if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
    table, updated = parse_rivne_html(r.text)
    log(f"Рівне: у таблиці днів: {len(table)}")
    days = []
    for day in (today, today + timedelta(days=1)):
        queues = table.get(day)
        if not queues or all(v is None for v in queues.values()):
            continue  # графіка на цей день ще немає
        rev = hashlib.sha1(json.dumps(queues, sort_keys=True).encode()).hexdigest()[:12]
        key = day.isoformat()
        if store.get(key, {}).get("rev") != rev:
            store[key] = {"rev": rev, "queues": queues,
                          "created": (updated or datetime.now(KYIV)).isoformat()}
            log(f"Рівне {key}: нова редакція {rev}")
        days.append(day)
    return days, None


REGIONS = {
    "volyn": {
        "name": "Волинська область",
        "icon": "🔷",
        "full": "«Волиньобленерго»",
        "lookup": LOOKUP_URL,
        "update": volyn_update,
    },
    "rivne": {
        "name": "Рівненська область",
        "icon": "🔶",
        "full": "«Рівнеобленерго»",
        "lookup": RIVNE_URL,
        "update": rivne_update,
    },
}


# ---------------------------------------------------------------- Telegram

class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.last_status = None

    def call(self, method, files=None, quiet=False, **data):
        payload = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
                   for k, v in data.items() if v is not None}
        try:
            r = http("POST", self.base + method, data=payload, files=files, timeout=60)
        except requests.RequestException as e:
            log(f"Telegram {method}: не вдалося з'єднатися ({e!r})")
            if not quiet:
                raise
            return None
        self.last_status = r.status_code
        if not r.ok:
            log(f"Telegram {method} помилка:", r.status_code, r.text[:200])
            if not quiet:
                r.raise_for_status()
            return None
        return r.json().get("result")

    def send(self, chat_id, text, markup=None):
        return self.call("sendMessage", quiet=True, chat_id=chat_id, text=text, parse_mode="HTML",
                         reply_markup=markup, disable_web_page_preview="true")

    def photo(self, chat_id, png, caption):
        return self.call("sendPhoto", quiet=True, chat_id=chat_id, caption=caption, parse_mode="HTML",
                         files={"photo": ("gpv.png", png, "image/png")})


BTN_GRAPH = "📅 Графік"
BTN_QUEUE = "⚙️ Моя черга"
MAIN_KEYBOARD = {
    "keyboard": [[{"text": BTN_GRAPH}, {"text": BTN_QUEUE}]],
    "resize_keyboard": True,
    "is_persistent": True,
}


def subs_summary(chat):
    """«Волинь: 3.2 · Рівненщина: 1.1» або «нічого не обрано»."""
    parts = [f"{REGIONS[r]['icon']} {REGIONS[r]['name']}: <b>{', '.join(q)}</b>"
             for r, q in chat["subs"].items() if q]
    return "\n" + "\n".join(parts) if parts else "нічого не обрано"


def region_keyboard(chat):
    rows = []
    for rid, r in REGIONS.items():
        qs = chat["subs"].get(rid)
        label = f"{r['icon']} {r['name']} — ✅ {', '.join(qs)}" if qs else f"{r['icon']} {r['name']} — не стежу"
        rows.append([{"text": label, "callback_data": f"r:{rid}"}])
    rows.append([{"text": "💾 Готово", "callback_data": "done"}])
    return {"inline_keyboard": rows}


def region_prompt(chat):
    return (
        "📍 <b>Оберіть область</b>, щоб налаштувати черги. Можна стежити за однією областю "
        "або за обома — тоді приходитимуть обидва графіки.\n\n"
        f"Зараз: {subs_summary(chat)}"
    )


def queue_keyboard(selected):
    rows, row = [], []
    for q in SUBQUEUES:
        row.append({"text": ("✅ " if q in selected else "") + q, "callback_data": f"q:{q}"})
        if len(row) == 4:
            rows.append(row)
            row = []
    rows.append([{"text": "⬅️ Області", "callback_data": "regions"},
                 {"text": "💾 Готово", "callback_data": "done"}])
    return {"inline_keyboard": rows}


def queue_prompt(region, selected):
    reg = REGIONS[region]
    chosen = ", ".join(selected) if selected else "не стежу"
    return (
        f"{reg['icon']} <b>{reg['name']}: оберіть підчергу</b> (можна кілька). Щоб не стежити за цією областю, "
        "зніміть усі позначки.\n"
        f"Зараз: <b>{chosen}</b>\n\n"
        f'Не знаєте свою підчергу? <a href="{reg["lookup"]}">Перевірте на сайті {reg["full"]}</a>.'
    )


HELLO = (
    "👋 Привіт! Я надсилаю графіки відключень світла для Волині та Рівненщини: "
    "щойно з'явиться графік на новий день або зміняться години для вашої черги.\n\n"
    "📅 <b>Графік</b> — графік на сьогодні й завтра\n"
    "⚙️ <b>Моя черга</b> — обрати область і чергу (можна обидві області)\n"
    "/stop — більше не надсилати сповіщення"
)
DELAY_NOTE = "\n\n⏳ Я перевіряю повідомлення раз на кілька хвилин, тож відповідаю не миттєво."
LOOP_MODE = False


def new_chat():
    return {"subs": {}, "edit": None, "sent": {}}


def handle_updates(tg, state, access, poll_timeout=0):
    """Обробляє повідомлення й кнопки. Повертає {chat_id: True} — кому надіслати графік."""
    chats = state["chats"]
    asked = {}
    updates = tg.call("getUpdates", quiet=True, offset=state.get("tg_offset"), timeout=poll_timeout,
                      allowed_updates=["message", "callback_query"]) or []
    if updates or not poll_timeout:
        log(f"Нових повідомлень боту: {len(updates)}")

    for upd in updates:
        state["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message")
        cb = upd.get("callback_query")
        src = msg or (cb or {}).get("message") or {}
        chat_id = str(src.get("chat", {}).get("id", ""))
        if not chat_id or src.get("chat", {}).get("type", "private") != "private":
            continue
        if cb:
            tg.call("answerCallbackQuery", quiet=True, callback_query_id=cb["id"])

        if chat_id not in chats:
            if not access.allows(chat_id):
                if msg:
                    tg.send(chat_id, "🔒 Це приватний бот.")
                continue
            if access.full(len(chats)):
                if msg:
                    tg.send(chat_id, "😔 Вибачте, бот зараз не приймає нових користувачів.")
                continue
        text = ((msg or {}).get("text") or "").strip()
        if text.startswith("/stop"):
            chats.pop(chat_id, None)
            tg.send(chat_id, "🔕 Готово, сповіщень більше не буде. Щоб повернутися, напишіть /start.",
                    {"remove_keyboard": True})
            continue

        chat = chats.setdefault(chat_id, new_chat())

        if cb:
            data = cb.get("data", "")
            mid = cb["message"]["message_id"]

            def edit(text_, markup=None):
                tg.call("editMessageText", quiet=True, chat_id=chat_id, message_id=mid, text=text_,
                        parse_mode="HTML", disable_web_page_preview="true", reply_markup=markup)

            if data.startswith("r:") and data[2:] in REGIONS:
                chat["edit"] = data[2:]
                edit(queue_prompt(chat["edit"], chat["subs"].get(chat["edit"], [])),
                     queue_keyboard(chat["subs"].get(chat["edit"], [])))
            elif data == "regions":
                edit(region_prompt(chat), region_keyboard(chat))
            elif data.startswith("q:") and data[2:] in SUBQUEUES and chat.get("edit") in REGIONS:
                reg = chat["edit"]
                qs = sorted(set(chat["subs"].get(reg, [])) ^ {data[2:]}, key=SUBQUEUES.index)
                if qs:
                    chat["subs"][reg] = qs
                else:
                    chat["subs"].pop(reg, None)
                edit(queue_prompt(reg, qs), queue_keyboard(qs))
            elif data == "done":
                chat["edit"] = None
                edit(f"💾 Збережено. {subs_summary(chat)}")
                if chat["subs"]:
                    chat["sent"] = {}
                    asked[chat_id] = True
            continue

        if text.startswith("/start"):
            tg.send(chat_id, HELLO + ("" if LOOP_MODE else DELAY_NOTE), MAIN_KEYBOARD)
            if not chat["subs"]:
                tg.send(chat_id, region_prompt(chat), region_keyboard(chat))
        elif text in (BTN_QUEUE, "/queue", "/cherga"):
            tg.send(chat_id, region_prompt(chat), region_keyboard(chat))
        elif text in (BTN_GRAPH, "/graph", "/grafik"):
            if chat["subs"]:
                asked[chat_id] = True
            else:
                tg.send(chat_id, region_prompt(chat), region_keyboard(chat))
        elif text and all(p in SUBQUEUES for p in text.replace(" ", ",").split(",") if p):
            # Номер, написаний текстом, — для області, яку зараз налаштовують,
            # або для єдиної обраної. Інакше просимо обрати область кнопкою.
            reg = chat.get("edit") or (next(iter(chat["subs"])) if len(chat["subs"]) == 1 else None)
            if reg not in REGIONS:
                tg.send(chat_id, region_prompt(chat), region_keyboard(chat))
                continue
            chat["subs"][reg] = sorted({p for p in text.replace(" ", ",").split(",") if p},
                                       key=SUBQUEUES.index)
            tg.send(chat_id, f"💾 Збережено. {subs_summary(chat)}", MAIN_KEYBOARD)
            chat["sent"] = {}
            asked[chat_id] = True
        else:
            tg.send(chat_id, "Натисніть кнопку внизу або напишіть номер підчерги, напр. <b>3.2</b>.",
                    MAIN_KEYBOARD)
    return asked


# -------------------------------------------------------------------- main

def build_text(region, day, today, info, queues, old_mine, first):
    day_word = "сьогодні" if day == today else "завтра"
    reg = REGIONS[region]
    lines = [
        f"{reg['icon']}{reg['icon']}{reg['icon']} <b>{reg['name'].upper()}</b>",
        f"⚡ <b>{'Графік' if first else 'Оновлено графік'} на {day_word}, {day:%d.%m}</b>",
        f"Редакція від {datetime.fromisoformat(info['created']):%H:%M %d.%m}",
        "",
    ]
    if info["queues"] is None:
        lines.append("Не вдалося автоматично прочитати години — дивіться картинку.")
        return "\n".join(lines)
    for q in queues:
        hrs = info["queues"].get(q)
        if hrs is None:
            lines.append(f"⏳ Черга <b>{q}</b>: графік очікується")
        elif hrs:
            lines.append(f"🔴 Черга <b>{q}</b>: {', '.join(hrs)}  (≈{hours_of(hrs):g} год без світла)")
        else:
            lines.append(f"🟢 Черга <b>{q}</b>: відключень немає")
        if old_mine is not None and q in old_mine and old_mine[q] != hrs:
            old = old_mine[q]
            lines.append(f"   було: {', '.join(old) if old else ('очікувався' if old is None else 'без відключень')}")
    return "\n".join(lines)


class Access:
    def __init__(self, allowed, public, max_users):
        self.allowed, self.public, self.max_users = allowed, public, max_users

    def allows(self, chat_id):
        return self.public or chat_id in self.allowed

    def full(self, n):
        return self.public and n >= self.max_users


def env_flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "так")


def setup():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed = {c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()}
    public = env_flag("PUBLIC")
    try:
        max_users = int(os.environ.get("MAX_USERS") or 100)
    except ValueError:
        max_users = 100
    default_queues = [q.strip() for q in os.environ.get("QUEUE", "").split(",") if q.strip() in SUBQUEUES]
    if not token or not (allowed or public):
        sys.exit("Не задано TELEGRAM_BOT_TOKEN, або не задано ні TELEGRAM_CHAT_ID, ні PUBLIC=true (див. README).")

    tg = Telegram(token)
    state = load_state(token)

    if state.get("commands_v") != 2:
        tg.call("setMyCommands", quiet=True, commands=[
            {"command": "graph", "description": "Графік на сьогодні й завтра"},
            {"command": "queue", "description": "Обрати область і чергу"},
            {"command": "stop", "description": "Не надсилати сповіщення"},
        ])
        state["commands_v"] = 2

    if not public:  # у приватному режимі лишаємо тільки дозволених
        state["chats"] = {k: v for k, v in state["chats"].items() if k in allowed}
    for cid in allowed:
        if cid not in state["chats"] and default_queues:
            state["chats"][cid] = {"subs": {"volyn": list(default_queues)}, "edit": None, "sent": {}}

    return tg, state, Access(allowed, public, max_users), env_flag("NOTIFY_ALL")


def check_and_notify(tg, state, notify_all, asked):
    today = datetime.now(KYIV).date()
    used = {r for c in state["chats"].values() for r, q in c["subs"].items() if q}
    blocked = set()

    for region in REGIONS:
        if region not in used:
            continue
        store = state["days"].setdefault(region, {})
        try:
            days, png_for = REGIONS[region]["update"](store, today)
        except Exception as e:  # одна область не має ламати іншу
            log(f"{REGIONS[region]['name']}: не вдалося отримати графік ({e!r})")
            continue

        for cid, chat in state["chats"].items():
            queues = chat["subs"].get(region)
            if not queues:
                continue
            for day in days:
                info = store[day.isoformat()]
                skey = f"{region}:{day.isoformat()}"
                sent = chat["sent"].get(skey)
                mine = {q: info["queues"].get(q) for q in queues} if info["queues"] else None
                changed = (sent is None
                           or (mine is not None and mine != sent.get("mine"))
                           or (mine is None and info["rev"] != sent.get("rev"))
                           or (notify_all and info["rev"] != sent.get("rev")))
                if not (changed or asked.get(cid)):
                    continue
                first = sent is None or bool(asked.get(cid))
                text = build_text(region, day, today, info, queues,
                                  None if first else sent.get("mine"), first)
                # Картинку надсилаємо лише тоді, коли години не вдалося прочитати автоматично
                if png_for and info["queues"] is None:
                    ok = tg.photo(cid, png_for(day), text)
                else:
                    ok = tg.send(cid, text, MAIN_KEYBOARD)
                if ok is None:
                    log(f"Не вдалося надіслати в чат …{cid[-3:]}")
                    if tg.last_status == 403:  # користувач заблокував бота
                        blocked.add(cid)
                        break
                    continue
                chat["sent"][skey] = {"rev": info["rev"], "mine": mine}
                log(f"{skey}: надіслано в чат …{cid[-3:]}")
            if asked.get(cid) and not days:
                tg.send(cid, f"{REGIONS[region]['icon']} {REGIONS[region]['name']}: графіків на сьогодні й завтра поки немає. "
                             "Щойно з'являться — надішлю.")

    for cid in blocked:
        state["chats"].pop(cid, None)
        log(f"Чат …{cid[-3:]} заблокував бота — видалено")

    # прибирання старих днів
    keep = (today - timedelta(days=1)).isoformat()
    for region, store in state["days"].items():
        state["days"][region] = {k: v for k, v in store.items() if k >= keep}
    for chat in state["chats"].values():
        chat["sent"] = {k: v for k, v in chat["sent"].items() if k.split(":")[-1] >= keep}


# ------------------------------------------------------------- файл стану

def _fernet(token):
    from cryptography.fernet import Fernet
    key = base64.urlsafe_b64encode(hashlib.sha256(b"svitlo-state:" + token.encode()).digest())
    return Fernet(key)


_TOKEN = None


def load_state(token):
    global _TOKEN
    _TOKEN = token
    state = {}
    if STATE_FILE.exists():
        raw = STATE_FILE.read_text("utf-8").strip()
        try:
            state = json.loads(raw) if raw.startswith("{") else json.loads(_fernet(token).decrypt(raw.encode()))
        except Exception as e:
            log(f"Не вдалося прочитати файл стану ({type(e).__name__}) — починаю з чистого аркуша")
            state = {}
    return migrate(state)


def migrate(state):
    v = state.get("v")
    if v == 4:
        return state
    if v == 3:  # одна область на користувача → окремі черги для кожної області
        for chat in state.get("chats", {}).values():
            region, queues = chat.pop("region", None), chat.pop("queues", [])
            chat["subs"] = {region: queues} if region and queues else {}
            chat["edit"] = None
        state["v"] = 4
        return state
    new = {"v": 4, "days": {}, "chats": {}, "tg_offset": state.get("tg_offset"),
           "commands_v": state.get("commands_v")}
    for cid, chat in (state.get("chats") or {}).items():  # стан найпершої версії (лише Волинь)
        new["chats"][cid] = {
            "subs": {"volyn": chat["queues"]} if chat.get("queues") else {},
            "edit": None,
            "sent": {f"volyn:{k}": v for k, v in (chat.get("sent") or {}).items()},
        }
    return new


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(_fernet(_TOKEN).encrypt(data).decode() + "\n", "utf-8")
    tmp.replace(STATE_FILE)


def main():
    """Один запуск — для GitHub Actions."""
    tg, state, access, notify_all = setup()
    asked = handle_updates(tg, state, access)
    save_state(state)  # кнопки вже оброблено — не обробляти їх вдруге, якщо далі буде збій
    check_and_notify(tg, state, notify_all, asked)
    save_state(state)


def main_loop(check_every=300):
    """Постійна робота — для сервера: відповідає одразу, графік перевіряє кожні 5 хвилин."""
    import time
    global LOOP_MODE
    LOOP_MODE = True
    tg, state, access, notify_all = setup()
    log("Бот запущено в постійному режимі")
    last_check = 0.0
    while True:
        try:
            asked = handle_updates(tg, state, access, poll_timeout=50)
            if asked or time.time() - last_check >= check_every:
                check_and_notify(tg, state, notify_all, asked)
                last_check = time.time()
            save_state(state)
        except KeyboardInterrupt:
            break
        except Exception as e:  # мережа, сайт обленерго тощо — чекаємо і пробуємо знову
            log(f"Помилка: {e!r}. Повтор за 30 с")
            save_state(state)
            time.sleep(30)


if __name__ == "__main__":
    if "--loop" in sys.argv:
        main_loop()
    else:
        main()
