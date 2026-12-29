#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "camoufox[geoip]>=0.4",
# ]
# ///
"""
Бережный парсер кафе и ресторанов в Алматы из 2GIS.

Как это работает (и почему так):
  * 2GIS закрывает веб антиботом ServicePipe и подписывает запросы к API —
    обычный Playwright/Chrome он детектит как автоматизацию и жёстко банит (Forbidden),
    даже с резидентного IP. Поэтому используется CAMOUFOX — антидетект-браузер
    (стелс-Firefox), который проходит антибот как настоящий браузер.
  * Все данные карточки 2GIS отдаёт прямо в HTML (var initialState = JSON.parse(...)),
    поэтому ключи/подписи к API не нужны — читаем встроенный JSON.
  * Браузер ходит НАПРЯМУЮ, мимо системного прокси (V2rayN): датацентровый выход
    антибот режет, резидентный (твой) — пропускает.

Поля: название, категория, район, адрес, сайт, телефон, email, Instagram,
рейтинг, число отзывов, средний чек (+ координаты).

Методология (ТЗ):
  * пауза 3–8 с между переходами, случайная;
  * пауза 10–20 мин после каждых 100–200 карточек, работа порциями по рубрикам;
  * настоящий браузер = реальный UA/заголовки/cookies;
  * сначала собираем ID (collect), потом открываем карточки (fetch);
  * результат пишется после КАЖДОЙ карточки (JSONL + CSV), всё резюмируется;
  * при антиботе/капче — длинная остановка на несколько часов. Капча не обходится.

Подготовка (один раз):
  camoufox fetch          # скачать стелс-браузер (если ещё не скачан)

Запуск:
  uv run parse_2gis.py collect     # собрать ID кафе/ресторанов
  uv run parse_2gis.py fetch        # выгрузить карточки
  uv run parse_2gis.py all          # всё подряд
  --headless                        # фон (по умолчанию видимое окно надёжнее)

ВАЖНО: запускать с резидентного (домашнего/мобильного) IP. Через датацентровый
VPN/VPS (в т.ч. обычный V2rayN-узел) антибот даст Forbidden.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------- #
#  Конфигурация
# --------------------------------------------------------------------------- #

CITY = "almaty"
BASE = f"https://2gis.kz/{CITY}"

RUBRICS = ["кафе", "ресторан", "кофейня", "столовая", "бар",
           "быстрое питание", "пиццерия", "суши-бар", "бургерная", "пекарня",
           "фудкорт", "караоке"]

MAX_PAGES = 400

MIN_DELAY, MAX_DELAY = 3.0, 8.0
BATCH_MIN, BATCH_MAX = 100, 200
LONG_PAUSE_MIN, LONG_PAUSE_MAX = 600, 1200
BLOCK_COOLDOWN = 3 * 3600
MAX_BLOCKS = 4
NAV_TIMEOUT = 45_000
SETTLE_MS = 6000            # сколько ждать прогрузки SSR-состояния
RESTART_EVERY = 300         # превентивный перезапуск браузера (camoufox падает на долгих сессиях)
CHALLENGE_TIMEOUT = 90      # сколько ждать прохождения JS-челленджа ServicePipe, с

DATA_DIR = Path("data")
IDS_FILE = DATA_DIR / "ids.json"
COLLECT_STATE = DATA_DIR / "collect_state.json"  # прогресс по рубрикам (резюм)
OUT_JSONL = DATA_DIR / "places.jsonl"
OUT_CSV = DATA_DIR / "places.csv"
LOG_FILE = DATA_DIR / "run.log"
CONTACTS_JSONL = DATA_DIR / "contacts.jsonl"   # все контакты карточки (команда contacts)

CSV_COLUMNS = [
    "id", "name", "category", "district", "address", "website",
    "phone", "email", "instagram", "rating", "review_count",
    "average_bill", "lon", "lat", "fetched_at",
]

FIRM_ID_RE = re.compile(r"/firm/(\d+)")


# --------------------------------------------------------------------------- #
#  Утилиты
# --------------------------------------------------------------------------- #

def log(msg: str) -> None:
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {msg}"
    print(line, flush=True)
    DATA_DIR.mkdir(exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def save_json(path: Path, data) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class Blocked(Exception):
    """Антибот / капча / Forbidden."""


class NavFailed(Exception):
    """Страницу не удалось открыть даже после перезапусков браузера."""


# --------------------------------------------------------------------------- #
#  Извлечение встроенного состояния из HTML
# --------------------------------------------------------------------------- #

def extract_state(html: str, varname: str = "initialState"):
    """Вытащить объект из `var initialState = JSON.parse('...')` в HTML."""
    marker = f"var {varname} = JSON.parse("
    i = html.find(marker)
    if i < 0:
        return None
    j = html.find("'", i)
    if j < 0:
        return None
    k = j + 1
    esc = False
    buf = []
    while k < len(html):
        c = html[k]
        if esc:
            buf.append(c); esc = False
        elif c == "\\":
            buf.append(c); esc = True
        elif c == "'":
            break
        else:
            buf.append(c)
        k += 1
    lit = "".join(buf)
    # снять JS-экранирование: \\ -> \ , \' -> ' , остальное (\" \u \n) оставить
    out = []
    m = 0
    while m < len(lit):
        c = lit[m]
        if c == "\\" and m + 1 < len(lit):
            n = lit[m + 1]
            if n == "'":
                out.append("'"); m += 2; continue
            if n == "\\":
                out.append("\\"); m += 2; continue
            out.append(c); out.append(n); m += 2; continue
        out.append(c); m += 1
    try:
        return json.loads("".join(out))
    except Exception:
        return None


def find_firm(obj, depth=0):
    if not isinstance(obj, (dict, list)) or depth > 12:
        return None
    if isinstance(obj, dict):
        if obj.get("id") and obj.get("name") and (
                "contact_groups" in obj or "address_name" in obj or "adm_div" in obj):
            return obj
        for v in obj.values():
            r = find_firm(v, depth + 1)
            if r:
                return r
    else:
        for v in obj:
            r = find_firm(v, depth + 1)
            if r:
                return r
    return None


# --------------------------------------------------------------------------- #
#  Браузер (camoufox, антидетект) с бережным троттлингом
# --------------------------------------------------------------------------- #

class Browser:
    def __init__(self, headless: bool = False):
        # Браузер ходит НАПРЯМУЮ, мимо системного прокси (V2rayN и пр.).
        for v in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                  "ALL_PROXY", "all_proxy"):
            os.environ.pop(v, None)
        self.headless = headless
        self.block_streak = 0
        self._start()

    def _start(self):
        try:
            from camoufox.sync_api import Camoufox
        except ImportError:
            log("Нет camoufox. Установите браузер: `camoufox fetch`,")
            log("и зависимости подтянет uv. Либо `uv tool install camoufox[geoip]`.")
            raise
        self._cm = Camoufox(headless=self.headless, os=["linux"], locale="ru-RU",
                            humanize=True)
        try:
            self.browser = self._cm.__enter__()
        except Exception:
            log("Не удалось запустить camoufox. Скачайте браузер: `camoufox fetch`.")
            raise
        self.page = self.browser.new_page()
        self.page.set_default_timeout(NAV_TIMEOUT)
        self.navs = 0

    def close(self):
        try:
            self._cm.__exit__(None, None, None)
        except Exception:
            pass

    def restart(self):
        self.close()
        time.sleep(10)
        self._start()

    def call(self, fn, *args):
        """Вызвать fn с автоперезапуском браузера: camoufox иногда падает
        (SEGV) после долгой работы. Blocked пробрасываем, после 3 сбоев — NavFailed."""
        if self.navs >= RESTART_EVERY:
            log(f"  Плановый перезапуск браузера после {self.navs} переходов.")
            self.restart()
        last = None
        for attempt in range(3):
            try:
                self.navs += 1
                return fn(*args)
            except Blocked:
                raise
            except Exception as e:
                last = e
                log(f"  Сбой браузера ({type(e).__name__}: {str(e)[:80]}). "
                    f"Перезапуск, попытка {attempt + 2}/3.")
                self.restart()
        raise NavFailed(str(last)[:120])

    def _sleep(self):
        time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

    def open_html(self, url: str) -> str:
        """Переход с паузой; вернуть HTML. Forbidden -> Blocked."""
        self._sleep()
        try:
            self.page.goto(url, wait_until="commit", timeout=NAV_TIMEOUT)
        except Exception as e:
            log(f"Ошибка загрузки {url}: {str(e)[:70]}. Жду 20 с, повтор.")
            time.sleep(20)
            self.page.goto(url, wait_until="commit", timeout=NAV_TIMEOUT)
        self.page.wait_for_timeout(SETTLE_MS)
        html = self._wait_challenge()
        head = html[:600].lower()
        if "forbidden" in head and ("bot" in head or "servicepipe" in head
                                    or "report" in head):
            raise Blocked(f"антибот на {url}")
        self.block_streak = 0
        return html

    @staticmethod
    def _is_challenge(html: str) -> bool:
        return ("initialState" not in html
                and ("js-challenge" in html or "servicepipe.tech" in html))

    def _safe_content(self) -> str:
        try:
            return self.page.content()
        except Exception:  # страница в процессе редиректа
            self.page.wait_for_timeout(1500)
            return self.page.content()

    def _wait_challenge(self) -> str:
        """Дождаться, пока JS-челлендж ServicePipe пройдёт сам (~20–30 с).
        Капчу не обходим: не прошёл за CHALLENGE_TIMEOUT -> Blocked."""
        html = self._safe_content()
        if not self._is_challenge(html):
            return html
        log("  JS-челлендж антибота, жду…")
        deadline = time.time() + CHALLENGE_TIMEOUT
        while time.time() < deadline:
            self.page.wait_for_timeout(2000)
            html = self._safe_content()
            if not self._is_challenge(html):
                self.page.wait_for_timeout(2000)
                return self._safe_content()
        raise Blocked(f"челлендж не пройден за {CHALLENGE_TIMEOUT} с на {self.page.url}")

    def firm(self, firm_id: str):
        url = f"{BASE}/firm/{firm_id}"
        for attempt in range(2):  # вторая попытка — сразу после челленджа бывает пусто
            html = self.open_html(url)
            # дать состоянию прогрузиться при необходимости
            for _ in range(3):
                if "initialState" in html and "contact_groups" in html:
                    break
                self.page.wait_for_timeout(1500)
                html = self._safe_content()
            state = extract_state(html)
            item = find_firm(state) if state else None
            if item:
                return item
        return None

    def list_ids(self, rubric: str, page_num: int):
        url = f"{BASE}/search/{rubric}/page/{page_num}"
        html = self.open_html(url)
        ids = list(dict.fromkeys(FIRM_ID_RE.findall(html)))
        if not ids:  # бывает сразу после челленджа: дочитать, иначе один раз переоткрыть
            self.page.wait_for_timeout(4000)
            html = self._safe_content()
            ids = list(dict.fromkeys(FIRM_ID_RE.findall(html)))
            if not ids:
                html = self.open_html(url)
                ids = list(dict.fromkeys(FIRM_ID_RE.findall(html)))
        no_results = bool(re.search(r"ничего не найд|ничего не нашл|по вашему запросу",
                                    html, re.I))
        return ids, no_results


# --------------------------------------------------------------------------- #
#  Парсинг полей
# --------------------------------------------------------------------------- #

def _district_from_adm(adm_div):
    # Алматы: district (Бостандыкский район); пригород: district_area (Карасайский район)
    by_type = {}
    for a in adm_div or []:
        by_type.setdefault(a.get("type"), a.get("name", ""))
    for t in ("district", "division", "district_area", "settlement", "city", "region"):
        if by_type.get(t):
            return by_type[t]
    return ""


def _contacts(item):
    website = phone = email = instagram = ""
    for group in item.get("contact_groups", []) or []:
        for c in group.get("contacts", []) or []:
            ctype = (c.get("type") or "").lower()
            val = c.get("value") or c.get("text") or c.get("url") or ""
            url = (c.get("url") or "").lower()
            if ctype == "phone" and not phone:
                phone = c.get("value") or val
            elif ctype == "email" and not email:
                email = val
            elif ctype == "website" and not website:
                website = c.get("url") or c.get("text") or val
            elif ctype == "instagram" and not instagram:
                instagram = c.get("url") or val
            elif "instagram.com" in url and not instagram:
                instagram = c.get("url") or val
    return website, phone, email, instagram


def all_contacts(item, firm_id: str) -> dict:
    """Все контакты карточки: телефоны, WhatsApp, Telegram + сырой список."""
    raw, phones, wa, tg = [], [], [], []
    for group in item.get("contact_groups", []) or []:
        for c in group.get("contacts", []) or []:
            ctype = (c.get("type") or "").lower()
            rec = {k: c.get(k) for k in ("type", "value", "text", "url", "comment")
                   if c.get(k)}
            raw.append(rec)
            val = c.get("value") or c.get("text") or c.get("url") or ""
            url = (c.get("url") or "").lower()
            if ctype == "phone" and val not in phones:
                phones.append(val)
            elif ctype == "whatsapp" or "wa.me" in url or "whatsapp" in url:
                if val not in wa:
                    wa.append(val)
            elif ctype == "telegram" or "t.me/" in url:
                if val not in tg:
                    tg.append(val)
    name = (item.get("name_ex") or {}).get("primary") or item.get("name") or ""
    return {"id": str(item.get("id", firm_id)).split("_")[0], "name": name,
            "phones": phones, "whatsapp": wa, "telegram": tg,
            "contacts_raw": raw, "fetched_at": now_iso()}


def _average_bill(item) -> str:
    # 2GIS: tag "food_service_avg_price", name "Чек 9000 ₸".
    # Не искать по подстроке "счёт" — она ловит "Наличный расчёт".
    for group in item.get("attribute_groups", []) or []:
        for attr in group.get("attributes", []) or []:
            name = (attr.get("name") or "").strip()
            tag = (attr.get("tag") or "").lower()
            if "avg_price" in tag or re.match(r"(средний\s+)?чек\b", name, re.I):
                return str(attr.get("value") or name)
    ctx = item.get("context") or {}
    for sf in ctx.get("stop_factors", []) or []:
        nm = sf.get("name") or ""
        if "чек" in nm.lower():
            return nm
    return ""


def parse_firm(item, firm_id: str) -> dict:
    name = (item.get("name_ex") or {}).get("primary") or item.get("name") or ""
    rubrics = item.get("rubrics", []) or []
    primary = [r.get("name") for r in rubrics if r.get("kind") == "primary" and r.get("name")]
    category = ", ".join(primary or [r.get("name", "") for r in rubrics if r.get("name")])
    district = _district_from_adm(item.get("adm_div"))
    addr = item.get("address_name") or (item.get("address") or {}).get("name") or ""
    website, phone, email, instagram = _contacts(item)
    reviews = item.get("reviews") or {}
    rating = reviews.get("general_rating") or reviews.get("org_rating") or ""
    rev_count = (reviews.get("general_review_count")
                 or reviews.get("org_review_count") or "")
    point = item.get("point") or {}
    return {
        "id": str(item.get("id", firm_id)),
        "name": name,
        "category": category,
        "district": district,
        "address": addr,
        "website": website,
        "phone": phone,
        "email": email,
        "instagram": instagram,
        "rating": rating,
        "review_count": rev_count,
        "average_bill": _average_bill(item),
        "lon": point.get("lon", ""),
        "lat": point.get("lat", ""),
        "fetched_at": now_iso(),
    }


# --------------------------------------------------------------------------- #
#  Сохранение / резюм / блокировки
# --------------------------------------------------------------------------- #

def _append_row(row: dict) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    with OUT_JSONL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    new_file = not OUT_CSV.exists()
    with OUT_CSV.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        if new_file:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in CSV_COLUMNS})


def _done_ids(redo_no_district: bool = False) -> set:
    done = set()
    if OUT_JSONL.exists():
        for line in OUT_JSONL.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                if redo_no_district and not row.get("district"):
                    continue
                if row.get("name"):  # пустые (сбойные) строки перекачиваем
                    done.add(str(row["id"]))
            except Exception:
                pass
    return done


def _compact() -> None:
    """Оставить одну строку на id (предпочтительно непустую) и пересобрать CSV."""
    if not OUT_JSONL.exists():
        return
    best: dict[str, dict] = {}
    for line in OUT_JSONL.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except Exception:
            continue
        rid = str(row.get("id"))
        if rid not in best or row.get("name") or not best[rid].get("name"):
            best[rid] = row
    tmp = OUT_JSONL.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n"
                           for r in best.values()), encoding="utf-8")
    tmp.replace(OUT_JSONL)
    tmp = OUT_CSV.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        w.writeheader()
        for r in best.values():
            w.writerow({k: r.get(k, "") for k in CSV_COLUMNS})
    tmp.replace(OUT_CSV)


def _handle_block(br: "Browser", e: Blocked):
    br.block_streak += 1
    log(f"⚠ {e}. Остановка на {BLOCK_COOLDOWN/3600:.1f} ч (блок #{br.block_streak}).")
    if br.block_streak >= MAX_BLOCKS:
        log("Слишком много блокировок подряд. Останавливаюсь. "
            "Смени IP на резидентный/мобильный и запусти снова — прогресс сохранён.")
        br.close()
        sys.exit(2)
    time.sleep(BLOCK_COOLDOWN)


# --------------------------------------------------------------------------- #
#  collect / fetch
# --------------------------------------------------------------------------- #

def collect(br: Browser):
    acc = load_json(IDS_FILE, {})
    state = load_json(COLLECT_STATE, {})
    log(f"Сбор ID. Уже собрано: {len(acc)}.")
    for rubric in RUBRICS:
        st = state.setdefault(rubric, {"next_page": 1, "done": False})
        if st["done"]:
            log(f"Рубрика «{rubric}» уже собрана, пропускаю.")
            continue
        page_num = st["next_page"]
        log(f"Рубрика «{rubric}», со стр. {page_num}.")
        empty_streak = 0
        while page_num <= MAX_PAGES:
            try:
                ids, no_results = br.call(br.list_ids, rubric, page_num)
            except Blocked as e:
                _handle_block(br, e)
                continue
            except NavFailed as e:
                log(f"  стр. {page_num} не открылась ({e}), пропускаю.")
                page_num += 1
                continue
            if no_results or not ids:
                empty_streak += 1
                if empty_streak >= 2:
                    log(f"  «{rubric}»: выдача закончилась на стр. {page_num}.")
                    break
            else:
                empty_streak = 0
            new = 0
            for i in ids:
                if i not in acc:
                    acc[i] = {"id": i, "rubric": rubric}
                    new += 1
            if new:
                save_json(IDS_FILE, acc)
            if page_num % 10 == 0:
                log(f"  стр. {page_num}, всего ID: {len(acc)}")
            page_num += 1
            st["next_page"] = page_num
            save_json(COLLECT_STATE, state)
        st["done"] = True
        save_json(COLLECT_STATE, state)
    save_json(IDS_FILE, acc)
    log(f"Сбор завершён. Уникальных карточек: {len(acc)}.")


def fetch(br: Browser, redo_no_district: bool = False):
    ids = load_json(IDS_FILE, {})
    if not ids:
        log("Нет собранных ID. Сначала `collect`.")
        return
    done = _done_ids(redo_no_district)
    todo = [k for k in ids if k not in done]
    log(f"Карточек всего {len(ids)}, готово {len(done)}, осталось {len(todo)}.")
    batch_limit = random.randint(BATCH_MIN, BATCH_MAX)
    in_batch = 0
    for n, firm_id in enumerate(todo, 1):
        failed = False
        while True:
            try:
                item = br.call(br.firm, firm_id)
                break
            except Blocked as e:
                _handle_block(br, e)
            except NavFailed as e:
                log(f"  {firm_id}: не открылась ({e}), пропускаю — возьмётся при перезапуске.")
                failed = True
                break
        if failed:
            continue
        if not item:
            log(f"  {firm_id}: нет данных (удалено?), пропускаю.")
            _append_row({"id": firm_id, "name": "", "fetched_at": now_iso()})
        else:
            row = parse_firm(item, firm_id)
            _append_row(row)
            if n % 20 == 0:
                log(f"  {n}/{len(todo)} — {row.get('name','')[:40]}")
        in_batch += 1
        if in_batch >= batch_limit:
            in_batch = 0
            batch_limit = random.randint(BATCH_MIN, BATCH_MAX)
            pause = random.uniform(LONG_PAUSE_MIN, LONG_PAUSE_MAX)
            log(f"Порция готова. Длинная пауза {pause/60:.1f} мин…")
            time.sleep(pause)
    _compact()
    log(f"Готово. Выгружено: {len(_done_ids())}. Файлы: {OUT_CSV}, {OUT_JSONL}")


def fetch_contacts(br: Browser, limit: int = 0):
    """Перекачать все карточки из places.csv и сохранить полные контакты."""
    ids = [r["id"] for r in csv.DictReader(OUT_CSV.open(encoding="utf-8")) if r.get("name")]
    done = set()
    if CONTACTS_JSONL.exists():
        for line in CONTACTS_JSONL.read_text(encoding="utf-8").splitlines():
            try:
                done.add(str(json.loads(line)["id"]))
            except Exception:
                pass
    todo = [k for k in ids if k not in done]
    if limit:
        todo = todo[:limit]
    log(f"Контакты: карточек {len(ids)}, готово {len(done)}, осталось {len(todo)}.")
    batch_limit = random.randint(BATCH_MIN, BATCH_MAX)
    in_batch = 0
    for n, firm_id in enumerate(todo, 1):
        item, failed = None, False
        while True:
            try:
                item = br.call(br.firm, firm_id)
                break
            except Blocked as e:
                _handle_block(br, e)
            except NavFailed as e:
                log(f"  {firm_id}: не открылась ({e}), возьмётся при перезапуске.")
                failed = True
                break
        if failed:
            continue
        row = all_contacts(item, firm_id) if item else {
            "id": firm_id, "name": "", "phones": [], "whatsapp": [], "telegram": [],
            "contacts_raw": [], "missing": True, "fetched_at": now_iso()}
        row["id"] = firm_id
        with CONTACTS_JSONL.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        if n % 20 == 0 or limit:
            log(f"  {n}/{len(todo)} — {row['name'][:30]} тел:{len(row['phones'])} "
                f"wa:{len(row['whatsapp'])}")
        in_batch += 1
        if in_batch >= batch_limit and n < len(todo):
            in_batch = 0
            batch_limit = random.randint(BATCH_MIN, BATCH_MAX)
            pause = random.uniform(LONG_PAUSE_MIN, LONG_PAUSE_MAX)
            log(f"Порция готова. Длинная пауза {pause/60:.1f} мин…")
            time.sleep(pause)
    log(f"Контакты готовы. Файл: {CONTACTS_JSONL}")


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #

def main():
    ap = argparse.ArgumentParser(description="Парсер кафе/ресторанов Алматы из 2GIS (camoufox)")
    ap.add_argument("command", choices=["collect", "fetch", "all", "contacts"])
    ap.add_argument("--limit", type=int, default=0, help="contacts: только N карточек (тест)")
    ap.add_argument("--redo-no-district", action="store_true",
                    help="fetch: перекачать карточки с пустым районом")
    ap.add_argument("--headless", action="store_true",
                    help="фоновый режим (по умолчанию — видимое окно)")
    args = ap.parse_args()

    DATA_DIR.mkdir(exist_ok=True)
    br = Browser(headless=args.headless)
    try:
        if args.command in ("collect", "all"):
            collect(br)
        if args.command in ("fetch", "all"):
            fetch(br, args.redo_no_district)
        if args.command == "contacts":
            fetch_contacts(br, args.limit)
    except KeyboardInterrupt:
        log("Прервано. Прогресс сохранён — продолжите той же командой.")
    finally:
        br.close()


if __name__ == "__main__":
    main()
