"""База номеров WhatsApp из уже собранных данных (без сети).

Источники:
  - 2GIS: контакт типа whatsapp (data/contacts.jsonl)            -> confirmed
  - 2GIS: все телефоны карточки (contacts.jsonl)                   -> likely
  - Instagram: ссылки wa.me / api.whatsapp.com / wa.clck.bar в био  -> confirmed
  - Instagram: телефон в строке био рядом со словом WhatsApp/ватсап  -> confirmed
  - 2GIS phone, Instagram public_phone, прочие телефоны из био       -> likely
    (только мобильные КЗ; городские 727 и т.п. отбрасываются)

Выход: data/whatsapp.csv — одна строка на заведение (лучший номер),
дубли номеров (сети) помечены duplicate_of.

    python3 whatsapp.py
"""
import csv
import json
import re
from pathlib import Path

DATA = Path("data")
OUT = DATA / "whatsapp.csv"

# Мобильные коды Казахстана (+7 7xx)
KZ_MOBILE = {"700", "701", "702", "703", "704", "705", "706", "707", "708",
             "747", "750", "751", "760", "761", "762", "763", "764",
             "771", "775", "776", "777", "778"}

WA_LINK_RE = re.compile(
    r"(?:wa\.me/|wa\.clck\.bar/|api\.whatsapp\.com/send/?\?(?:[^#]*&)?phone=)\+?(\d{10,12})",
    re.I)
PHONE_RE = re.compile(r"(?:\+\s?7|\b8|\b7)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}\b")
WA_WORD_RE = re.compile(r"whats\s?app|ватс\s?ап|вотсап|ватсап|wa\.me|\bwa\b", re.I)


def norm(raw: str) -> str:
    d = re.sub(r"\D", "", raw or "")
    if len(d) == 10 and d[0] == "7":
        d = "7" + d
    elif len(d) == 11 and d[0] == "8":
        d = "7" + d[1:]
    return "+" + d if len(d) == 11 and d[0] == "7" else ""


def is_mobile(p: str) -> bool:
    return bool(p) and p[2:5] in KZ_MOBILE


def main():
    places = {r["id"]: r for r in csv.DictReader(open(DATA / "places.csv"))}
    ig = json.loads((DATA / "instagram_emails.json").read_text())
    gis = {}
    cpath = DATA / "contacts.jsonl"
    if cpath.exists():
        for line in cpath.read_text().splitlines():
            try:
                r = json.loads(line)
                gis[r["id"]] = r
            except Exception:
                pass
    mail = {}
    for fn, st in (("mailing_valid.csv", "valid"), ("mailing_catch_all.csv", "catch_all")):
        for r in csv.DictReader(open(DATA / fn)):
            mail.setdefault(r["id"], (r["email"], st))

    rows = []
    for pid, p in places.items():
        cand = {}  # phone -> (confidence, [sources])

        def add(phone, conf, src):
            if not phone or not is_mobile(phone):
                return
            c, s = cand.get(phone, ("likely", []))
            if conf == "confirmed":
                c = "confirmed"
            if src not in s:
                s.append(src)
            cand[phone] = (c, s)

        g = gis.get(pid) or {}
        for link in g.get("whatsapp", []):
            m = WA_LINK_RE.search(link)
            add(norm(m.group(1) if m else link), "confirmed", "2gis_wa")
        for ph in g.get("phones", []):
            add(norm(ph), "likely", "2gis")
        v = ig.get(pid) or {}
        for link in v.get("bio_links", []) or []:
            for m in WA_LINK_RE.finditer(link):
                add(norm(m.group(1)), "confirmed", "ig_wa_link")
        for line in (v.get("bio") or "").splitlines():
            wa_line = bool(WA_WORD_RE.search(line))
            for m in PHONE_RE.finditer(line):
                add(norm(m.group(0)), "confirmed" if wa_line else "likely",
                    "ig_bio_wa" if wa_line else "ig_bio")
        add(norm(v.get("public_phone", "")), "likely", "ig_public_phone")
        add(norm(p.get("phone", "")), "likely", "2gis")

        if not cand:
            continue
        # лучший: confirmed, потом больше источников, потом 2gis-номер
        best = sorted(cand.items(), key=lambda kv: (
            kv[1][0] != "confirmed", -len(kv[1][1]), "2gis" not in kv[1][1]))[0]
        phone, (conf, srcs) = best
        email, est = mail.get(pid, ("", ""))
        rows.append({
            "id": pid, "name": p["name"], "category": p["category"],
            "district": p["district"], "address": p["address"],
            "wa_phone": phone, "wa_confidence": conf, "wa_source": "+".join(srcs),
            "other_phones": " ".join(k for k in cand if k != phone),
            "email": email, "email_status": est,
            "instagram": p["instagram"], "rating": p["rating"],
            "review_count": p["review_count"], "duplicate_of": "",
        })

    # сначала confirmed и с почтой — чтобы при дублях оставался лучший
    rows.sort(key=lambda r: (r["wa_confidence"] != "confirmed", not r["email"],
                             -float(r["review_count"] or 0)))
    seen = {}
    for r in rows:
        if r["wa_phone"] in seen:
            r["duplicate_of"] = seen[r["wa_phone"]]
        else:
            seen[r["wa_phone"]] = r["id"]

    with open(OUT, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    uniq = [r for r in rows if not r["duplicate_of"]]
    conf = sum(r["wa_confidence"] == "confirmed" for r in uniq)
    with_mail = sum(bool(r["email"]) for r in uniq)
    print(f"заведений с мобильным: {len(rows)}; уникальных номеров: {len(uniq)}")
    print(f"  confirmed (wa-ссылка/WhatsApp в био): {conf}")
    print(f"  likely (мобильный, не проверен): {len(uniq) - conf}")
    print(f"  из них в email-базе: {with_mail} / {len(mail)}")
    print(f"  карточек 2GIS перекачано: {len(gis)} / {len(places)}")
    print(f"-> {OUT}")


if __name__ == "__main__":
    main()
