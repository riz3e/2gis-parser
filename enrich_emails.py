#!/usr/bin/env python3
"""
Дополнение базы email-адресами и подготовка списка для рассылки.

Шаги:
  site    — обойти сайты заведений (главная + «Контакты»/«О нас»), собрать
            опубликованные адреса (mailto, текст, Cloudflare-обфускация).
            Результат: data/site_emails.json (резюм).
  build   — собрать data/emails.csv: одна строка на заведение+email, источник
            (2gis / site / instagram), страница-доказательство, флаг «личный»,
            дубли по email и домену сайта. Списки для рассылки — после verify.

Адреса не придумываются: берётся только то, что найдено на страницах самого
заведения. Соцсети/агрегаторы (tiktok, wa.me, 2gis…) как «сайт» не обходятся.

Запуск: ~/.local/share/uv/tools/camoufox/bin/python enrich_emails.py site|build
"""
from __future__ import annotations

import os
import csv
import html as htmlmod
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import httpx

DATA = Path("data")
PLACES = DATA / "places.csv"
SITE_EMAILS = DATA / "site_emails.json"
IG_EMAILS = DATA / "instagram_emails.json"   # заполняется отдельно (нужен логин)
EMAILS_CSV = DATA / "emails.csv"

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/126.0 Safari/537.36")
TIMEOUT = 15
MAX_PAGES_PER_SITE = 4
WORKERS = 8

# «сайты», которые на деле не сайт заведения
SKIP_DOMAINS = (
    "tiktok.com", "instagram.com", "facebook.com", "vk.com", "wa.me", "whatsapp.com",
    "t.me", "telegram.me", "youtube.com", "2gis.", "google.", "goo.gl", "yandex.",
    "clck.ru", "go.link", "linktr.ee", "glovoapp.com", "wolt.com", "chocofood.kz",
    "apple.com", "play.google.com", "ok.ru", "twitter.com", "x.com",
)
CONTACT_HINTS = ("contact", "kontakt", "контакт", "about", "o-nas", "о-нас", "onas",
                 "о нас", "связ", "svyaz", "info", "rekvizit", "реквизит", "franch",
                 "франш", "cooperation", "сотруднич", "career", "ваканс")

EMAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]{0,63}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}")
BAD_EMAIL_DOMAINS = ("example.", "sentry", "wixpress.com", "domain.", "email.com",
                     "yourdomain", "site.com", "mysite", "test.", "tilda.ws", "tildacdn",
                     "godaddy", "w3.org", "schema.org",
                     # платформы/хостинг/платёжки/заглушки — не адрес заведения
                     "kamiqr.com", "tiptoppay", "ps.kz", "official.com",
                     "accor-customercare", "taplink", "tilda.cc", "cloudpayments",
                     "kaspi.kz", "halykbank", "2gis", "wolt.com", "glovoapp")
BAD_LOCALPARTS = ("noreply", "no-reply", "donotreply", "abuse", "privacy", "postmaster",
                  "webmaster", "mailer-daemon")
BAD_TLDS = ("png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "ico", "woff", "woff2")

FREEMAIL = {"gmail.com", "mail.ru", "bk.ru", "inbox.ru", "list.ru", "internet.ru",
            "yandex.ru", "yandex.kz", "ya.ru", "yahoo.com", "icloud.com", "me.com",
            "outlook.com", "hotmail.com", "live.com", "rambler.ru", "googlemail.com",
            "proton.me", "protonmail.com"}
BUSINESS_WORDS = ("info", "cafe", "kafe", "caffe", "coffee", "cofe", "kofe", "resto",
                  "restaurant", "rest", "bar", "pub", "grill", "food", "pizza", "sushi",
                  "burger", "bistro", "kitchen", "lounge", "order", "zakaz", "booking",
                  "bron", "reserv", "office", "group", "hall", "banket", "event",
                  "delivery", "dostavka", "almaty", "kz", "hr", "marketing", "manager",
                  "admin", "director", "support", "hello", "team", "company", "shop",
                  "store", "bakery", "pekar", "tea", "chai", "doner", "lavash", "kebab",
                  "shashlik", "plov", "dastarkhan", "halal", "home", "house", "club",
                  "studio", "brand", "franch", "corp", "ltd", "too", "ip")


# --------------------------------------------------------------------------- #

def load_places():
    return list(csv.DictReader(PLACES.open(encoding="utf-8")))


def norm_domain(url: str) -> str:
    if not url:
        return ""
    if "://" not in url:
        url = "http://" + url
    return urlparse(url).netloc.lower().split(":")[0].removeprefix("www.")


MULTI_TENANT = ("taplink.cc", "taplink.ws", "linkin.bio", "mssg.me", "hipolink.me")


def site_key(url: str) -> str:
    """Ключ сайта: домен; для мультитенантных хостингов (taplink…) — домен+путь."""
    d = norm_domain(url)
    if d in MULTI_TENANT:
        u = url if "://" in url else "http://" + url
        return d + urlparse(u).path.rstrip("/").lower()
    return d


def clean_email(e: str) -> str | None:
    e = unquote(e).strip().strip(".,;:()[]<>\"'").lower()
    e = e.removeprefix("mailto:")
    if not EMAIL_RE.fullmatch(e):
        return None
    dom = e.split("@", 1)[1]
    if dom.rsplit(".", 1)[-1] in BAD_TLDS + ("example", "invalid", "test", "local"):
        return None
    if any(b in e.split("@", 1)[0] for b in BAD_LOCALPARTS):
        return None
    if any(b in dom for b in BAD_EMAIL_DOMAINS):
        return None
    if re.search(r"\d{2,}x\d", e):  # image@2x.png и т.п.
        return None
    return e


def cf_decode(hexstr: str) -> str:
    key = int(hexstr[:2], 16)
    return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))


def extract_emails(html: str) -> set[str]:
    found = set()
    text = htmlmod.unescape(html)
    for m in re.findall(r"mailto:([^\"'?>\s]+)", text, re.I):
        e = clean_email(m)
        if e:
            found.add(e)
    for h in re.findall(r'data-cfemail="([0-9a-fA-F]+)"', html):
        try:
            e = clean_email(cf_decode(h))
            if e:
                found.add(e)
        except Exception:
            pass
    # текст без тегов/скриптов, чтобы не ловить мусор из JS-бандлов
    visible = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    visible = re.sub(r"<[^>]+>", " ", visible)
    visible = re.sub(r"\s*[\[(]at[\])]\s*", "@", visible)
    visible = re.sub(r"\s*[\[(]dot[\])]\s*", ".", visible)
    for m in EMAIL_RE.findall(visible):
        e = clean_email(m)
        if e:
            found.add(e)
    return found


def contact_links(base: str, html: str) -> list[str]:
    links = []
    host = norm_domain(base)
    for href, label in re.findall(r'<a[^>]+href="([^"#]+)"[^>]*>(.*?)</a>', html, re.S | re.I):
        blob = (href + " " + re.sub(r"<[^>]+>", " ", label)).lower()
        if any(h in blob for h in CONTACT_HINTS):
            u = urljoin(base, href)
            if norm_domain(u) == host and u.startswith("http") and u not in links:
                links.append(u)
    return links[:MAX_PAGES_PER_SITE - 1]


def crawl_site(client: httpx.Client, url: str) -> dict:
    if "://" not in url:
        url = "http://" + url
    res = {"url": url, "emails": {}, "error": ""}
    try:
        r = client.get(url)
        pages = [(str(r.url), r.text)]
        for link in contact_links(str(r.url), r.text):
            try:
                rr = client.get(link)
                if rr.status_code < 400:
                    pages.append((str(rr.url), rr.text))
            except Exception:
                pass
        for purl, html in pages:
            for e in extract_emails(html):
                res["emails"].setdefault(e, purl)
    except Exception as ex:
        res["error"] = f"{type(ex).__name__}: {str(ex)[:80]}"
    return res


def cmd_site():
    rows = load_places()
    done = json.loads(SITE_EMAILS.read_text()) if SITE_EMAILS.exists() else {}
    # один обход на домен
    urls: dict[str, str] = {}
    for r in rows:
        w = r["website"].strip()
        d = norm_domain(w)
        if not d or any(s in d for s in SKIP_DOMAINS):
            continue
        urls.setdefault(site_key(w), w)
    todo = {d: u for d, u in urls.items() if d not in done}
    print(f"доменов {len(urls)}, готово {len(done)}, осталось {len(todo)}", flush=True)
    lock = threading.Lock()

    def work(d, u):
        # сначала напрямую (казахстанские сайты), при ошибке — через системный прокси
        with httpx.Client(headers={"User-Agent": UA, "Accept-Language": "ru,en;q=0.8"},
                          timeout=TIMEOUT, follow_redirects=True, verify=False,
                          trust_env=False) as c:
            res = crawl_site(c, u)
        if res["error"]:
            with httpx.Client(headers={"User-Agent": UA}, timeout=TIMEOUT,
                              follow_redirects=True, verify=False) as c:
                res2 = crawl_site(c, u)
            if not res2["error"]:
                res = res2
        return d, res

    n = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        futs = [ex.submit(work, d, u) for d, u in todo.items()]
        for f in as_completed(futs):
            d, res = f.result()
            with lock:
                done[d] = res
                n += 1
                if n % 25 == 0 or n == len(todo):
                    SITE_EMAILS.write_text(json.dumps(done, ensure_ascii=False, indent=1))
                    print(f"  {n}/{len(todo)}", flush=True)
    SITE_EMAILS.write_text(json.dumps(done, ensure_ascii=False, indent=1))
    ok = sum(1 for v in done.values() if v["emails"])
    err = sum(1 for v in done.values() if v["error"])
    print(f"готово: доменов с email {ok}, ошибок {err}")


# --------------------------------------------------------------------------- #
#  build
# --------------------------------------------------------------------------- #

TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяәғқңөұүһі",
              ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n",
               "o", "p", "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "sch", "", "y", "",
               "e", "yu", "ya", "a", "g", "k", "n", "o", "u", "u", "h", "i"]))


def translit(s: str) -> str:
    return "".join(TR.get(c, c) for c in s.lower())


def tokens(s: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", translit(s)) if len(t) >= 3}


def personal_suspect(email: str, row: dict) -> bool:
    """Похоже на личный адрес физлица (а не рабочий адрес заведения)?"""
    local, dom = email.split("@", 1)
    venue = tokens(row.get("name", "")) | tokens(row.get("instagram", "").rsplit("/", 1)[-1]) \
        | tokens(norm_domain(row.get("website", "")).split(".")[0])
    lt = translit(local)
    if any(t in lt for t in venue if len(t) >= 4):
        return False
    if dom not in FREEMAIL:
        return False          # корпоративный домен — рабочий адрес
    if any(w in lt for w in BUSINESS_WORDS):
        return False
    return True               # gmail/mail.ru без признаков заведения — скорее физлицо


def cmd_build():
    rows = load_places()
    site = json.loads(SITE_EMAILS.read_text()) if SITE_EMAILS.exists() else {}
    ig = json.loads(IG_EMAILS.read_text()) if IG_EMAILS.exists() else {}
    out = []
    for r in rows:
        cands: dict[str, tuple[str, str]] = {}
        if r["email"]:
            e = clean_email(r["email"])
            if e:
                cands[e] = ("2gis", f"https://2gis.kz/almaty/firm/{r['id']}")
        d = norm_domain(r["website"])
        for e, purl in (site.get(site_key(r["website"]), {}).get("emails") or {}).items():
            cands.setdefault(e, ("site", purl))
        for e, purl in (ig.get(r["id"], {}).get("emails") or {}).items():
            cands.setdefault(e, ("instagram", purl))
        for e, (src, purl) in cands.items():
            out.append({
                "id": r["id"], "name": r["name"], "category": r["category"],
                "district": r["district"], "website": r["website"],
                "site_domain": site_key(r["website"]) if d else "", "instagram": r["instagram"], "phone": r["phone"],
                "email": e, "email_source": src, "email_source_url": purl,
                "personal_suspect": int(personal_suspect(e, r)),
            })
    # дубли: по email и по домену сайта (сеть заведений = один получатель).
    # На домен остаётся лучший адрес: не личный > корпоративный > ролевой (info@…).
    def rank(o):
        local, dom = o["email"].split("@", 1)
        return (o["personal_suspect"], dom in FREEMAIL,
                not local.startswith(("info", "hello", "office", "booking", "order")))
    out.sort(key=rank)
    seen_e, seen_d = set(), set()
    for o in out:
        dom_ok = o["site_domain"] and not any(s in o["site_domain"] for s in SKIP_DOMAINS)
        dup = ""
        if o["email"] in seen_e:
            dup = "email"
        elif dom_ok and o["site_domain"] in seen_d:
            dup = "domain"
        o["duplicate_of"] = dup
        seen_e.add(o["email"])
        if dom_ok:
            seen_d.add(o["site_domain"])
    out.sort(key=lambda o: (o["name"].lower(), o["id"]))
    cols = list(out[0].keys()) if out else []
    with EMAILS_CSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(out)
    uniq = [o for o in out if not o["duplicate_of"]]
    print(f"строк {len(out)}, уникальных {len(uniq)}, "
          f"личных-подозр. {sum(o['personal_suspect'] for o in uniq)}")
    from collections import Counter
    print("по источнику:", Counter(o["email_source"] for o in uniq))
    print("заведений с email:", len({o['id'] for o in out}), "из", len(rows))


# --------------------------------------------------------------------------- #
#  sitejs — повторный обход сайтов без email в браузере (контакты через JS)
# --------------------------------------------------------------------------- #

def cmd_sitejs():
    from camoufox.sync_api import Camoufox
    site = json.loads(SITE_EMAILS.read_text())
    todo = [k for k, v in site.items() if not v["emails"] and not v.get("js_checked")]
    print(f"сайтов без email: {len(todo)}", flush=True)
    with Camoufox(headless=True, locale="ru-RU") as b:
        page = b.new_page()
        page.set_default_timeout(30000)
        for n, key in enumerate(todo, 1):
            v = site[key]
            url = v["url"]
            try:
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(3500)
                html = page.content()
                pages = [(page.url, html)]
                for link in contact_links(page.url, html)[:2]:
                    try:
                        page.goto(link, wait_until="domcontentloaded")
                        page.wait_for_timeout(2500)
                        pages.append((page.url, page.content()))
                    except Exception:
                        pass
                for purl, h in pages:
                    for e in extract_emails(h):
                        v["emails"].setdefault(e, purl)
            except Exception as ex:
                v["js_error"] = f"{type(ex).__name__}: {str(ex)[:80]}"
            v["js_checked"] = True
            if n % 20 == 0 or n == len(todo):
                SITE_EMAILS.write_text(json.dumps(site, ensure_ascii=False, indent=1))
                found = sum(1 for k in todo[:n] if site[k]["emails"])
                print(f"  {n}/{len(todo)}, найдено на {found}", flush=True)
    SITE_EMAILS.write_text(json.dumps(site, ensure_ascii=False, indent=1))


# --------------------------------------------------------------------------- #
#  insta — профили Instagram в camoufox через системный прокси (напрямую IG
#  заблокирован). Без логина доступны biography и bio_links; email кнопки
#  «Связаться» (business_email) — только с куками (IG_COOKIES = data/ig_cookies.json).
# --------------------------------------------------------------------------- #

IG_COOKIES = DATA / "ig_cookies.json"


def ig_username(url: str) -> str:
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", url or "")
    u = m.group(1).lower() if m else ""
    return "" if u in ("p", "reel", "stories", "explore", "accounts") else u


def _json_str(html: str, key: str):
    m = re.search(r'"%s":("(?:[^"\\]|\\.)*"|null)' % key, html)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def cmd_insta():
    import os, random
    from camoufox.sync_api import Camoufox
    rows = load_places()
    data = json.loads(IG_EMAILS.read_text()) if IG_EMAILS.exists() else {}
    with_email = {r["id"] for r in rows if r["email"]}
    todo = []
    seen_user = set()
    for r in rows:
        u = ig_username(r["instagram"])
        if not u or r["id"] in with_email or u in seen_user:
            continue
        seen_user.add(u)
        if r["id"] in data and data[r["id"]].get("status") in ("ok", "missing"):
            continue
        todo.append((r["id"], u))
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else len(todo)
    todo = todo[:limit]
    print(f"профилей к обходу: {len(todo)}", flush=True)
    px = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    kw = dict(headless=True, locale="ru-RU")
    if px:
        kw.update(proxy={"server": px}, geoip=False, i_know_what_im_doing=True)
    walls = 0
    with Camoufox(**kw) as b:
        ctx = b.new_context()
        logged_in = IG_COOKIES.exists()
        if logged_in:
            ctx.add_cookies(json.loads(IG_COOKIES.read_text()))
        page = ctx.new_page()
        page.set_default_timeout(45000)
        for n, (pid, u) in enumerate(todo, 1):
            time.sleep(random.uniform(4, 9))
            url = f"https://www.instagram.com/{u}/"
            rec = {"username": u, "emails": {}, "bio_links": [], "status": ""}
            try:
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(4000)
                html = page.content()
                bio = _json_str(html, "biography")
                if "accounts/login" in page.url or (bio is None and "xig_user_by_username" not in html
                                                    and "недоступен" not in html):
                    rec["status"] = "wall"
                    walls += 1
                elif bio is None:
                    rec["status"] = "missing"   # профиль удалён/недоступен
                    walls = 0
                else:
                    walls = 0
                    rec["status"] = "ok"
                    rec["bio"] = bio
                    for e in extract_emails(htmlmod.escape(bio)):
                        rec["emails"].setdefault(e, url)
                    for k in ("business_email", "public_email"):
                        v = _json_str(html, k)
                        if v and clean_email(v):
                            rec["emails"].setdefault(clean_email(v), url + " (Связаться)")
                    rec["bio_links"] = sorted(set(
                        json.loads(f'"{x}"') for x in re.findall(r'"url":"(https?:[^"]+)"',
                                                                   html[html.find('"bio_links"'):][:3000])
                    )) if '"bio_links"' in html else []
            except Exception as ex:
                rec["status"] = "error"
                rec["error"] = f"{type(ex).__name__}: {str(ex)[:80]}"
            data[pid] = rec
            if n % 10 == 0 or n == len(todo):
                IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                ok = sum(1 for v in data.values() if v["status"] == "ok")
                em = sum(1 for v in data.values() if v["emails"])
                print(f"  {n}/{len(todo)}: ok {ok}, с email {em}, wall-подряд {walls}", flush=True)
            if walls >= 5:
                print("Instagram требует логин/лимит. Пауза 30 мин.", flush=True)
                IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                time.sleep(1800)
                walls = 0
    IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))


IG_SESSION = DATA / "kid.json"   # экспорт кук Instagram (Cookie-Editor JSON)
IG_MOBILE_UA = ("Instagram 309.1.0.41.113 Android (31/12; 420dpi; 1080x2280; samsung; "
                "SM-G991B; o1s; exynos2100; ru_RU; 541635890)")


def _ig_mobile_client() -> httpx.Client:
    """Клиент мобильного API: веб-сессия -> Bearer IGT:2 (как в instagrapi).
    Поле public_email = email кнопки «Связаться», в вебе его нет."""
    import base64, uuid
    from urllib.parse import unquote as uq
    ck = {c["name"]: uq(c["value"]) for c in json.loads(IG_SESSION.read_text())}
    tok = base64.b64encode(json.dumps({"ds_user_id": ck["ds_user_id"], "sessionid": ck["sessionid"]},
                                      separators=(",", ":")).encode()).decode()
    headers = {
        "User-Agent": IG_MOBILE_UA, "x-ig-app-id": "567067343352427",
        "x-ig-capabilities": "3brTvw==", "x-ig-connection-type": "WIFI",
        "accept-language": "ru-RU", "Authorization": "Bearer IGT:2:" + tok,
        "ig-u-ds-user-id": ck["ds_user_id"], "x-ig-device-id": str(uuid.uuid4()),
        "x-ig-android-id": "android-" + uuid.uuid4().hex[:16],
        "x-ig-app-locale": "ru_RU", "x-ig-device-locale": "ru_RU",
    }
    return httpx.Client(timeout=25, headers=headers)  # через системный прокси


def cmd_instaapi():
    import random
    rows = load_places()
    data = json.loads(IG_EMAILS.read_text()) if IG_EMAILS.exists() else {}
    todo, seen = [], set()
    for r in rows:
        u = ig_username(r["instagram"])
        if not u or r["email"] or u in seen:
            continue
        seen.add(u)
        if data.get(r["id"], {}).get("api_status") in ("ok", "missing"):
            continue
        todo.append((r["id"], u))
    print(f"профилей к обходу (мобильное API): {len(todo)}", flush=True)
    c = _ig_mobile_client()
    fails = 0
    for n, (pid, u) in enumerate(todo, 1):
        rec = data.setdefault(pid, {"username": u, "emails": {}, "bio_links": [], "status": ""})
        url = f"https://www.instagram.com/{u}/"
        for attempt in range(4):
            try:
                x = c.get(f"https://i.instagram.com/api/v1/users/{u}/usernameinfo/")
                body = x.text
            except Exception as ex:
                x, body = None, f"{type(ex).__name__}"
            if x is not None and x.status_code == 200 and '"user"' in body:
                j = x.json()["user"]
                rec["api_status"] = "ok"
                rec["is_business"] = j.get("is_business")
                rec["category"] = j.get("category")
                rec["bio"] = j.get("biography") or rec.get("bio")
                rec["external_url"] = j.get("external_url")
                rec["public_phone"] = j.get("contact_phone_number") or j.get("public_phone_number")
                pe = clean_email(j.get("public_email") or "")
                if pe:
                    rec["emails"].setdefault(pe, url + " (кнопка «Связаться»)")
                for e in extract_emails(htmlmod.escape(rec.get("bio") or "")):
                    rec["emails"].setdefault(e, url + " (шапка профиля)")
                fails = 0
                break
            if x is not None and x.status_code == 404 or "User not found" in body:
                rec["api_status"] = "missing"
                break
            low = body.lower()
            if "challenge_required" in low or "login_required" in low or "checkpoint" in low:
                IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                print(f"Аккаунт требует подтверждения/логина: {body[:150]}. Стоп.", flush=True)
                return
            wait = 900 * (attempt + 1)
            print(f"  {u}: {getattr(x, 'status_code', '-')} {body[:100]!r} — пауза {wait//60} мин", flush=True)
            time.sleep(wait)
        else:
            rec["api_status"] = "error"
            fails += 1
            if fails >= 5:
                IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                print("5 ошибок подряд — стоп.", flush=True)
                return
        if n % 20 == 0 or n == len(todo):
            IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
            em = sum(1 for v in data.values() if v.get("emails"))
            print(f"  {n}/{len(todo)}, профилей с email: {em}", flush=True)
        time.sleep(random.uniform(15, 25))
        if n % 100 == 0:
            p = random.uniform(600, 1200)
            print(f"  пауза {p/60:.0f} мин", flush=True)
            time.sleep(p)
    IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))


def cmd_biolinks():
    """Обойти ссылки из шапки Instagram (taplink, сайт) и взять опубликованные email."""
    data = json.loads(IG_EMAILS.read_text())
    n = 0
    with httpx.Client(headers={"User-Agent": UA}, timeout=TIMEOUT, follow_redirects=True,
                      verify=False) as c:
        for pid, rec in data.items():
            if rec.get("status") != "ok" or rec.get("links_checked"):
                continue
            for link in rec.get("bio_links", [])[:3]:
                d = norm_domain(link)
                if any(s in d for s in SKIP_DOMAINS if s not in ("clck.ru",)):
                    continue
                res = crawl_site(c, link)
                for e, purl in res["emails"].items():
                    rec["emails"].setdefault(e, purl + " (ссылка из Instagram)")
            rec["links_checked"] = True
            n += 1
            if n % 25 == 0:
                IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
                print(f"  {n}", flush=True)
    IG_EMAILS.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    print("профилей с email:", sum(1 for v in data.values() if v["emails"]))


# --------------------------------------------------------------------------- #
#  verify — локальная проверка: синтаксис → MX → SMTP RCPT (без отправки)
# --------------------------------------------------------------------------- #

VERIFY_FILE = DATA / "verify.json"
HELO_NAME = os.environ.get("HELO_NAME", "localhost")
INVALID_HINTS = ("5.1.1", "5.1.0", "5.1.10", "does not exist", "no such user",
                 "user unknown", "unknown user", "recipient address rejected",
                 "mailbox unavailable", "not found", "invalid recipient",
                 "no mailbox", "mailbox not found", "undeliverable")
_mx_cache: dict[str, list[str]] = {}


def mx_hosts(dom: str) -> list[str]:
    if dom in _mx_cache:
        return _mx_cache[dom]
    hosts: list[str] = []
    for attempt in range(3):
        try:
            r = httpx.get("https://dns.google/resolve", params={"name": dom, "type": "MX"},
                          timeout=15).json()
            ans = [a for a in r.get("Answer", []) if a.get("type") == 15]
            hosts = [h for _, h in sorted((int(a["data"].split()[0]),
                                           a["data"].split()[1].rstrip(".")) for a in ans)
                     if h]
            if not hosts and r.get("Status") == 0:  # нет MX → пробуем A (RFC 5321)
                ra = httpx.get("https://dns.google/resolve",
                               params={"name": dom, "type": "A"}, timeout=15).json()
                if any(a.get("type") == 1 for a in ra.get("Answer", [])):
                    hosts = [dom]
            break
        except Exception:
            time.sleep(3)
    _mx_cache[dom] = hosts
    return hosts


def smtp_check(emails: list[str], dom: str) -> dict[str, tuple[str, str]]:
    """Одна SMTP-сессия на домен: RCPT по каждому адресу + случайный адрес
    для определения catch-all. Письмо не отправляется (нет DATA)."""
    import smtplib, random, string
    hosts = mx_hosts(dom)
    if not hosts:
        return {e: ("invalid", "no MX/A record") for e in emails}
    probe = "zz" + "".join(random.choices(string.ascii_lowercase + string.digits, k=14)) \
        + "@" + dom
    last_err = ""
    for host in hosts[:2]:
        try:
            s = smtplib.SMTP(host, 25, timeout=25, local_hostname=HELO_NAME)
            s.ehlo()
            code, msg = s.mail("")
            if code >= 400:
                s.quit()
                last_err = f"MAIL FROM {code} {msg[:80]!r}"
                continue
            res = {}
            for e in emails + [probe]:
                code, msg = s.rcpt(e)
                txt = msg.decode(errors="replace").replace("\n", " ")[:150]
                if 200 <= code < 300:
                    res[e] = ("accept", f"{code} {txt}")
                elif code >= 500 and any(h in txt.lower() for h in INVALID_HINTS):
                    res[e] = ("invalid", f"{code} {txt}")
                else:  # 4xx грейлистинг / 5.7.x политика / блок IP
                    res[e] = ("unknown", f"{code} {txt}")
                time.sleep(1.0)
            try:
                s.quit()
            except Exception:
                pass
            catch_all = res[probe][0] == "accept"
            out = {}
            for e in emails:
                st, why = res[e]
                if st == "accept":
                    st = "catch_all" if catch_all else "valid"
                out[e] = (st, why)
            return out
        except Exception as ex:
            last_err = f"{type(ex).__name__}: {str(ex)[:80]}"
    return {e: ("unknown", last_err) for e in emails}


MAILRU_DOMAINS = {"mail.ru", "bk.ru", "inbox.ru", "list.ru", "internet.ru"}


def mailru_check(email: str) -> tuple[str, str]:
    """Mail.ru принимает любой RCPT (catch-all), но у него есть публичная проверка
    существования логина (форма регистрации). Идёт напрямую, через прокси режется."""
    try:
        r = httpx.post("https://account.mail.ru/api/v1/user/exists", data={"email": email},
                       headers={"User-Agent": UA}, timeout=15, trust_env=False)
        j = r.json()
        if j.get("status") == 403:
            return ("rate", "mail.ru api: 403 rate limit")
        ex = j["body"]["exists"]
        return ("valid", "mail.ru: account exists") if ex else \
            ("invalid", "mail.ru: account does not exist")
    except Exception as e:
        return ("unknown", f"mail.ru api: {type(e).__name__}")


def cmd_verify():
    rows = list(csv.DictReader(EMAILS_CSV.open(encoding="utf-8")))
    cache = json.loads(VERIFY_FILE.read_text()) if VERIFY_FILE.exists() else {}
    retry_unknown = "--retry-unknown" in sys.argv
    emails = sorted({r["email"] for r in rows})
    todo = [e for e in emails if e not in cache
            or (retry_unknown and cache[e]["status"] == "unknown")
            or (e.split("@")[1] in MAILRU_DOMAINS and "mail.ru:" not in cache[e]["detail"])]
    by_dom: dict[str, list[str]] = {}
    for e in [x for x in todo if x.split("@")[1] in MAILRU_DOMAINS]:
        for attempt in range(6):
            st, why = mailru_check(e)
            if st != "rate":
                break
            print("  mail.ru: лимит, пауза 5 мин", flush=True)
            time.sleep(300)
        if st == "rate":
            st = "unknown"
        cache[e] = {"status": st, "detail": why, "checked_at": time.strftime("%F %T")}
        VERIFY_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
        time.sleep(20)
    todo = [x for x in todo if x.split("@")[1] not in MAILRU_DOMAINS]
    for e in todo:
        by_dom.setdefault(e.split("@", 1)[1], []).append(e)
    print(f"адресов {len(emails)}, проверить {len(todo)} ({len(by_dom)} доменов)", flush=True)
    for i, (dom, lst) in enumerate(by_dom.items(), 1):
        for k in range(0, len(lst), 15):  # не больше 15 RCPT за сессию
            chunk = lst[k:k + 15]
            for e, (st, why) in smtp_check(chunk, dom).items():
                cache[e] = {"status": st, "detail": why, "checked_at": time.strftime("%F %T")}
            VERIFY_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))
            time.sleep(2)
        if i % 10 == 0:
            print(f"  доменов {i}/{len(by_dom)}", flush=True)
    from collections import Counter
    print("итог:", Counter(cache[e]["status"] for e in emails))


# --------------------------------------------------------------------------- #
#  export — списки для рассылки
# --------------------------------------------------------------------------- #

def cmd_export():
    rows = list(csv.DictReader(EMAILS_CSV.open(encoding="utf-8")))
    cache = json.loads(VERIFY_FILE.read_text()) if VERIFY_FILE.exists() else {}
    for r in rows:
        v = cache.get(r["email"], {})
        r["verify_status"] = v.get("status", "")
        r["verify_detail"] = v.get("detail", "")
    cols = list(rows[0].keys())
    with EMAILS_CSV.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    send = [r for r in rows if not r["duplicate_of"] and r["personal_suspect"] == "0"]
    lists = {
        "mailing_valid.csv": [r for r in send if r["verify_status"] == "valid"],
        "mailing_catch_all.csv": [r for r in send if r["verify_status"] == "catch_all"],
        "review_unknown.csv": [r for r in send if r["verify_status"] in ("unknown", "")],
        "review_personal.csv": [r for r in rows if not r["duplicate_of"]
                                and r["personal_suspect"] == "1"],
    }
    for name, lst in lists.items():
        with (DATA / name).open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(lst)
        print(f"{name}: {len(lst)}")


if __name__ == "__main__":
    import warnings
    warnings.filterwarnings("ignore")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"site": cmd_site, "sitejs": cmd_sitejs, "insta": cmd_insta, "instaapi": cmd_instaapi, "biolinks": cmd_biolinks, "build": cmd_build,
     "verify": cmd_verify, "export": cmd_export}.get(cmd, lambda: print(__doc__))()
