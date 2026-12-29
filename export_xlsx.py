"""Сводит все собранные данные 2GIS в data/2gis_almaty.xlsx (без сети).
Запуск: uv run --with openpyxl export_xlsx.py"""
import csv, json, re
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

D = Path(__file__).parent / "data"
jl = lambda f: [json.loads(x) for x in open(D / f, encoding="utf-8") if x.strip()]
places, contacts = jl("places.jsonl"), {k["id"]: k for k in jl("contacts.jsonl")}
found = {}
for e in csv.DictReader(open(D / "emails.csv", encoding="utf-8-sig")):
    if e["email"] and e["email_source"] != "2gis" and e["verify_status"] != "invalid":
        found.setdefault(e["id"], []).append(e["email"])

def uniq(xs):
    return list(dict.fromkeys(x for x in xs if x))

def wa(url):
    u = urlparse(url)
    m = re.fullmatch(r"/\+?(\d{10,15})/?", u.path)
    num = m.group(1) if m else re.sub(r"\D", "", parse_qs(u.query).get("phone", [""])[0])
    return "+" + num if num else url

def bill(s):
    m = re.fullmatch(r"Чек (\d+)\s*₸", s or "")
    return int(m.group(1)) if m else (s or None)

COLS = [("Название", 34), ("Категория", 22), ("Район", 24), ("Адрес", 34), ("Телефоны", 32),
        ("WhatsApp", 28), ("Telegram", 28), ("Instagram", 38), ("Сайт", 32), ("Email (2GIS)", 30),
        ("Email (с сайта/Instagram)", 32), ("Другие соцсети", 34), ("Рейтинг", 10), ("Отзывов", 10),
        ("Средний чек, ₸", 16), ("Долгота", 12), ("Широта", 12), ("Ссылка 2GIS", 44), ("ID 2GIS", 20),
        ("Дата сбора", 13)]
rows = []
for p in places:
    k = contacts.get(p["id"], {})
    t = {}
    for c in k.get("contacts_raw", []):
        t.setdefault(c["type"], []).append(c.get("url") or c["value"])
    j = lambda xs: ", ".join(uniq(xs)) or None
    mails = uniq([p["email"].lower()] + [x.lower() for x in t.get("email", [])])
    other = [u for s in ("facebook", "vkontakte", "youtube", "viber", "twitter", "odnoklassniki", "linkedin")
             for u in t.get(s, [])]
    num = lambda v: v if v != "" else None
    rows.append([p["name"], p["category"] or None, p["district"], p["address"] or None,
        j(t.get("phone") or [p["phone"]]), j(map(wa, t.get("whatsapp", []))), j(t.get("telegram", [])),
        j(t.get("instagram") or [p["instagram"]]), j(t.get("website") or [p["website"]]), j(mails),
        j(x for x in found.get(p["id"], []) if x.lower() not in mails), j(other),
        num(p["rating"]), num(p["review_count"]), bill(p["average_bill"]), num(p["lon"]), num(p["lat"]),
        f"https://2gis.kz/almaty/firm/{p['id']}", p["id"], p["fetched_at"][:10]])
rows.sort(key=lambda r: -(r[13] or 0))

wb = Workbook(); ws = wb.active; ws.title = "2GIS Алматы"
ws.append([c for c, _ in COLS])
base, link = Font(name="Arial", size=10), Font(name="Arial", size=10, color="0563C1", underline="single")
for n, r in enumerate(rows, 2):
    for i, v in enumerate(r, 1):
        c = ws.cell(n, i)
        c.value = v
        if isinstance(v, str): c.data_type = "s"   # «=...» в названии не должно стать формулой
        c.font = base
    c = ws.cell(n, 18); c.hyperlink = c.value; c.font = link
    ws.cell(n, 15).number_format = "#,##0"
for i, (_, w) in enumerate(COLS, 1):
    ws.column_dimensions[get_column_letter(i)].width = w
    h = ws.cell(1, i); h.font = Font(name="Arial", size=10, bold=True)
    h.fill = PatternFill("solid", fgColor="E7E6E6"); h.alignment = Alignment(vertical="center")
ws.freeze_panes = "B2"; ws.auto_filter.ref = ws.dimensions
out = D / "2gis_almaty.xlsx"; wb.save(out)
print(out, len(rows))
for i, (c, _) in enumerate(COLS): print(c, sum(r[i] is not None for r in rows))
