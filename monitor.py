#!/usr/bin/env python3
"""
Rohlík banner monitor (MVP)

Sleduje, které značky se zobrazují v RM display bannerech na Rohlik.cz:
  - homepage     Homepage banner
  - search_btf   Search Result BTF banner (na keywordu nezáleží)
  - cart_review  Cart review banner (funguje i s prázdným anonymním košíkem)
  - recipe_detail Recipe detail banner (stejný pro všechny recepty)

Každé volání je nový anonymní uživatel (bez cookies). Vzorkuje se adaptivně:
volá se, dokud přestanou přibývat nové bannery (saturace), v mezích min/max.
Výstupy (append) v data/:
  observations.csv  1 řádek = banner x placement x běh
  runs.csv          1 řádek = placement x běh (kvalita dat, fallback, saturace)
  banner_catalog.csv  číselník bannerů (značka, třída, odkaz, kreativa, first/last seen)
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
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

BASE = "https://www.rohlik.cz"
TZ = ZoneInfo("Europe/Prague")
ROOT = Path(__file__).resolve().parent
CONFIG_DIR = ROOT / "config"
DATA_DIR = ROOT / "data"

USER_AGENT = os.environ.get(
    "MONITOR_UA",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "cs-CZ,cs;q=0.9"}

# Search BTF nereaguje na keyword; obecný dotaz je bezpečnější než nesmysl.
SEARCH_PARAMS = {
    "search": "mléko",
    "offset": "0",
    "limit": "30",
    "companyId": "1",
    "filterData": '{"filters":[]}',
    "canCorrect": "true",
}

# min/max = počet načtení na běh, patience = kolik načtení po sobě bez nového banneru => stop
PLACEMENTS = {
    "homepage": {"min": 30, "max": 120, "patience": 30},
    "search_btf": {"min": 15, "max": 80, "patience": 12},
    "cart_review": {"min": 15, "max": 80, "patience": 12},
    "recipe_detail": {"min": 15, "max": 80, "patience": 12},
}
DELAY_SECONDS = (0.6, 1.6)
FALLBACK_RETRY_WAIT = 120  # s; když běh vrátí 100 % house, jednou se zopakuje
MAX_ERRORS_PER_PLACEMENT = 5

OBS_FIELDS = [
    "date", "run_ts", "run_slot", "placement", "banner_id", "brand", "advertiser_class",
    "click_type", "format", "tracking_pixel", "seen", "slot1", "samples", "seen_rate", "run_status",
]
RUN_FIELDS = [
    "date", "run_ts", "run_slot", "placement", "samples", "unique_banners",
    "unique_brands_excl_house", "house_share", "status", "saturated", "errors", "note",
]
CAT_FIELDS = [
    "banner_id", "placement", "brand", "advertiser_class", "click_type", "format",
    "tracking_pixel", "link", "product_ids", "image", "first_seen", "last_seen",
]


# --------------------------------------------------------------------------- HTTP
class FetchError(RuntimeError):
    pass


def http_get(path: str, params=None, as_json: bool = True):
    """Jedno anonymní volání (bez session => bez cookies). 3 pokusy s backoffem."""
    last = None
    for attempt in range(3):
        try:
            r = requests.get(BASE + path, params=params, headers=HEADERS, timeout=25)
            if r.status_code in (403, 429, 503):
                hint = " (pravděpodobně Cloudflare/bot ochrana)" if "cf-ray" in r.headers else ""
                raise FetchError(f"HTTP {r.status_code} na {path}{hint}")
            r.raise_for_status()
            return r.json() if as_json else r.text
        except (requests.RequestException, ValueError, FetchError) as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise FetchError(str(last))


# --------------------------------------------------------------------------- parsing
def is_banner(d) -> bool:
    return isinstance(d, dict) and {"id", "link", "productIds", "impressionId"} <= d.keys()


def find_banners(node, out=None) -> list[dict]:
    """Rekurzivně najde objekty bannerů v JSON odpovědi."""
    if out is None:
        out = []
    if is_banner(node):
        out.append(node)
    elif isinstance(node, dict):
        for v in node.values():
            find_banners(v, out)
    elif isinstance(node, list):
        for v in node:
            find_banners(v, out)
    return out


def dedupe(banners: list[dict]) -> list[dict]:
    seen, out = set(), []
    for b in banners:
        if b["id"] not in seen:
            seen.add(b["id"])
            out.append(b)
    return out


def parse_cart_html(html: str) -> list[dict]:
    """Cart review bannery jsou v dehydrated React Query state pod queryKey cartReviewBanners."""
    dec = json.JSONDecoder()
    qk = re.search(r'"queryKey"\s*:\s*\[\s*"cartReviewBanners"\s*\]', html)
    if qk:
        starts = [m for m in re.finditer(r'"state"\s*:\s*\{\s*"data"\s*:\s*', html[:qk.start()])]
        if starts:
            try:
                data, _ = dec.raw_decode(html, starts[-1].end())
                found = find_banners(data)
                if found:
                    return dedupe(found)
            except ValueError:
                pass
    # záloha: obecný scan objektů banneru s kreativou z /smp/
    found = []
    for m in re.finditer(r'\{\s*"id"\s*:\s*\d+\s*,\s*"link"\s*:', html):
        try:
            obj, _ = dec.raw_decode(html, m.start())
        except ValueError:
            continue
        if is_banner(obj) and "/smp/" in json.dumps(obj.get("image") or {}):
            found.append(obj)
    return dedupe(found)


def fetch_homepage() -> list[dict]:
    return dedupe(find_banners(http_get("/services/frontend-service/v2/homepage/components/trade-banners/web")))


def fetch_search_btf() -> list[dict]:
    j = http_get("/services/frontend-service/search-metadata", params=SEARCH_PARAMS)
    data = j.get("data", j) if isinstance(j, dict) else j
    node = data.get("mediumRectangleBanners", data) if isinstance(data, dict) else data
    return dedupe(find_banners(node))


def fetch_cart_review() -> list[dict]:
    # JSON endpoint; HTML stránka košíku je z datacenter IP blokovaná Cloudflarem (403).
    # parse_cart_html() zůstává jako záloha pro lokální běh.
    return dedupe(find_banners(http_get("/api/v1/cart-review/banners")))


def fetch_recipe_detail() -> list[dict]:
    # Recipe detail banner nezávisí na konkrétním receptu (queryKey bez id receptu).
    return dedupe(find_banners(http_get("/api/v1/recipe-detail-banners")))


FETCHERS = {
    "homepage": fetch_homepage,
    "search_btf": fetch_search_btf,
    "cart_review": fetch_cart_review,
    "recipe_detail": fetch_recipe_detail,
}


def normalize(b: dict) -> dict:
    img = (b.get("standardBannerImage") or b.get("image") or {}).get("path") or ""
    return {
        "banner_id": str(b["id"]),
        "link": b.get("link") or "",
        "product_ids": [int(x) for x in (b.get("productIds") or [])],
        "format": "video" if (b.get("videoUrl") or b.get("standardBannerVideoUrl")) else "static",
        "tracking_pixel": 1 if b.get("trackingPixel") else 0,
        "image": img,
    }


def click_type(link: str) -> str:
    u = urlparse(link)
    host = (u.netloc or "www.rohlik.cz").lower()
    if not host.endswith("rohlik.cz"):
        return "external"
    p = u.path
    if p.startswith("/tema/product-page-"):
        return "product_page"
    if p.startswith("/tema/"):
        return "microsite"
    if re.fullmatch(r"/\d+(-[^/]*)?/?", p):
        return "product"
    return "other"


# --------------------------------------------------------------------------- config
def load_house_brands() -> set[str]:
    path = CONFIG_DIR / "house_brands.txt"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return {l.strip().lower() for l in lines if l.strip() and not l.startswith("#")}


def load_overrides() -> list[dict]:
    path = CONFIG_DIR / "overrides.csv"
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if (r.get("pattern") or "").strip()]


def match_override(link: str, overrides: list[dict]):
    for r in overrides:
        if r["pattern"].strip().lower() in link.lower():
            return r["brand"].strip(), r["advertiser_class"].strip()
    return None


# --------------------------------------------------------------------------- brands
def fetch_brands(product_ids: list[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    ids = list(dict.fromkeys(product_ids))
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        try:
            res = http_get("/api/v1/products", params=[("products", str(p)) for p in chunk])
        except FetchError as e:
            print(f"  ! brand lookup selhal: {e}", file=sys.stderr)
            continue
        for p in res if isinstance(res, list) else []:
            out[int(p["id"])] = (p.get("brand") or "").strip()
    return out


def norm_key(s: str) -> str:
    """Normalizace pro porovnání značky s doménou: bez diakritiky, malá písmena, jen a-z0-9."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


def known_brands(catalog: dict) -> dict[str, str]:
    """Značky ověřené přes produkty (endemic/house) z katalogu => {norm_key: název}."""
    out = {}
    for r in catalog.values():
        b = (r.get("brand") or "").strip()
        if (r.get("advertiser_class") in ("endemic", "house") and r.get("click_type") != "external"
                and b and not b.startswith("microsite:")):
            out.setdefault(norm_key(b), b)
    return out


def brand_from_domain(host: str, known: dict[str, str]) -> str | None:
    """milka.cz -> Milka, pokud Milka už známe jako značku prodávanou na Rohlíku."""
    parts = [p for p in host.split(".") if p]
    label = norm_key(parts[-2] if len(parts) >= 2 else host)
    return known.get(label) if len(label) >= 3 else None


def classify(nb: dict, brand_map: dict[int, str], house: set[str], overrides: list[dict],
             known: dict[str, str] | None = None) -> tuple[str, str]:
    """Vrátí (brand, advertiser_class). Třídy: house, endemic, near-endemic, non-endemic, unknown.

    Pořadí: overrides.csv > značka produktů v banneru > externí doména (známá značka => endemic,
    jinak non-endemic) > microsite bez produktů = unknown > ostatní interní odkazy = house.
    Automaticky odvozené třídy u externích odkazů a microsite ukazuje dashboard v tabulce „K ověření“.
    """
    ov = match_override(nb["link"], overrides)
    if ov:
        return ov
    ct = click_type(nb["link"])
    brands = [brand_map.get(p, "") for p in nb["product_ids"][:5]]
    brands = [b for b in brands if b]
    if brands:
        brand = Counter(brands).most_common(1)[0][0]
        return brand, "house" if brand.lower() in house else "endemic"
    if ct == "external":
        host = urlparse(nb["link"]).netloc.lower().removeprefix("www.")
        brand = brand_from_domain(host, known or {})
        if brand:
            return brand, "house" if brand.lower() in house else "endemic"
        return host, "non-endemic"  # near-endemic jen ručně přes overrides.csv
    if ct == "microsite":
        slug = urlparse(nb["link"]).path.rstrip("/").split("/")[-1]
        return f"microsite:{slug}", "unknown"
    if ct == "other":
        return "Rohlík (interní promo)", "house"
    return "?", "unknown"


# --------------------------------------------------------------------------- sampling
def sample_placement(name: str, fetch_fn, cfg: dict, sleep=time.sleep) -> dict:
    counts, slot1, meta = Counter(), Counter(), {}
    samples = errors = since_new = 0
    note = ""
    while samples < cfg["max"]:
        try:
            banners = fetch_fn()
        except FetchError as e:
            errors += 1
            note = str(e)[:200]
            if errors >= MAX_ERRORS_PER_PLACEMENT:
                break
            sleep(5)
            continue
        samples += 1
        new = False
        for i, b in enumerate(banners):
            nb = normalize(b)
            bid = nb["banner_id"]
            if bid not in meta:
                meta[bid] = nb
                new = True
            counts[bid] += 1
            if i == 0:
                slot1[bid] += 1
        since_new = 0 if new else since_new + 1
        if samples >= cfg["min"] and since_new >= cfg["patience"]:
            break
        sleep(random.uniform(*DELAY_SECONDS))
    return {
        "samples": samples, "counts": counts, "slot1": slot1, "meta": meta, "errors": errors,
        "saturated": since_new >= cfg["patience"], "note": note,
    }


def house_share(res: dict, labels: dict[str, tuple[str, str]]) -> float:
    total = sum(res["counts"].values())
    if not total:
        return 0.0
    h = sum(c for bid, c in res["counts"].items() if labels.get(bid, ("", ""))[1] == "house")
    return h / total


# --------------------------------------------------------------------------- storage
def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def append_csv(path: Path, fields: list[str], rows: list[dict]):
    if not rows:
        return
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerows(rows)


def write_csv(path: Path, fields: list[str], rows: list[dict]):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


# Časová okna (Europe/Prague, hodiny [od, do)). Workflow se spouští každou hodinu,
# protože GitHub plánované běhy zpožďuje; v každém okně proběhne sběr jen jednou denně.
WINDOWS = [("rano", 7, 11), ("poledne", 12, 16), ("vecer", 18, 22)]


def run_slot(dt: datetime) -> str | None:
    for name, start, end in WINDOWS:
        if start <= dt.hour < end:
            return name
    return None


PROBLEM_STATUSES = ("error", "empty")


def last_status(runs: list[dict], placement: str) -> str | None:
    rows = [r for r in runs if r.get("placement") == placement]
    return rows[-1].get("status") if rows else None


def slot_done(date: str, slot: str) -> bool:
    """True, když už dnes v tomto okně proběhl běh s daty (ok/fallback/empty)."""
    return any(r.get("date") == date and r.get("run_slot") == slot and r.get("status") in ("ok", "fallback", "empty")
               for r in read_csv(DATA_DIR / "runs.csv"))


# --------------------------------------------------------------------------- main
def run(placements: list[str], quick: bool = False, dry_run: bool = False, force: bool = False,
        fetchers=None, brand_fetcher=None, sleep=time.sleep, now: datetime | None = None) -> int:
    fetchers = fetchers or FETCHERS
    brand_fetcher = brand_fetcher or fetch_brands
    now = (now or datetime.now(TZ)).replace(microsecond=0)
    run_ts, date, slot = now.isoformat(), now.date().isoformat(), run_slot(now)
    if not force:
        if slot is None:
            print(f"{run_ts}: mimo časová okna {WINDOWS}, nic nespouštím.")
            return 0
        if slot_done(date, slot):
            print(f"{run_ts}: okno '{slot}' už dnes proběhlo, nic nespouštím.")
            return 0
    slot = slot or "mimo_okno"
    house, overrides = load_house_brands(), load_overrides()

    prev_runs = read_csv(DATA_DIR / "runs.csv")
    catalog = {r["banner_id"]: r for r in read_csv(DATA_DIR / "banner_catalog.csv")}
    known = known_brands(catalog)
    obs_rows, run_rows, summary = [], [], []
    ok_placements = 0

    for name in placements:
        cfg = dict(PLACEMENTS[name])
        if quick:
            cfg.update(min=3, max=5, patience=2)
        print(f"[{name}] vzorkuji (min {cfg['min']}, max {cfg['max']})")
        res = sample_placement(name, fetchers[name], cfg, sleep=sleep)

        def label(r):
            need = [p for nb in r["meta"].values() for p in nb["product_ids"][:5]
                    if nb["banner_id"] not in catalog or not catalog[nb["banner_id"]].get("brand")]
            bmap = brand_fetcher(need) if need else {}
            out = {}
            for bid, nb in r["meta"].items():
                cached = catalog.get(bid)
                if cached and cached.get("brand") and not match_override(nb["link"], overrides):
                    out[bid] = (cached["brand"], cached["advertiser_class"])
                else:
                    out[bid] = classify(nb, bmap, house, overrides, known)
            return out

        labels = label(res)
        status = "ok" if res["samples"] else "error"
        if res["samples"] and not res["meta"]:
            status = "empty"  # odpovědi bez bannerů: změna API/HTML nebo prázdný inventory
        hs = house_share(res, labels)
        if res["samples"] and hs >= 0.999 and not quick:
            print(f"[{name}] 100 % house ads => pravděpodobně fallback, opakuji za {FALLBACK_RETRY_WAIT} s")
            sleep(FALLBACK_RETRY_WAIT)
            retry = sample_placement(name, fetchers[name], cfg, sleep=sleep)
            rlabels = label(retry)
            if retry["samples"] and house_share(retry, rlabels) < 0.999:
                res, labels, hs = retry, rlabels, house_share(retry, rlabels)
            else:
                status = "fallback"
        elif res["samples"] and hs >= 0.999:
            status = "fallback"
        if res["meta"]:
            ok_placements += 1

        non_house = set()
        for bid, nb in res["meta"].items():
            brand, cls = labels[bid]
            if cls != "house":
                non_house.add(brand)
            seen = res["counts"][bid]
            obs_rows.append({
                "date": date, "run_ts": run_ts, "run_slot": slot, "placement": name,
                "banner_id": bid, "brand": brand, "advertiser_class": cls,
                "click_type": click_type(nb["link"]), "format": nb["format"],
                "tracking_pixel": nb["tracking_pixel"], "seen": seen, "slot1": res["slot1"][bid],
                "samples": res["samples"], "seen_rate": f"{seen / res['samples']:.3f}",
                "run_status": status,
            })
            c = catalog.get(bid, {})
            catalog[bid] = {
                "banner_id": bid, "placement": name, "brand": brand, "advertiser_class": cls,
                "click_type": click_type(nb["link"]), "format": nb["format"],
                "tracking_pixel": nb["tracking_pixel"], "link": nb["link"],
                "product_ids": " ".join(map(str, nb["product_ids"])), "image": nb["image"],
                "first_seen": c.get("first_seen") or date, "last_seen": date,
            }
        run_rows.append({
            "date": date, "run_ts": run_ts, "run_slot": slot, "placement": name,
            "samples": res["samples"], "unique_banners": len(res["meta"]),
            "unique_brands_excl_house": len(non_house), "house_share": f"{hs:.3f}",
            "status": status, "saturated": int(res["saturated"]), "errors": res["errors"],
            "note": res["note"],
        })
        summary.append((name, res, labels, status, hs))

    report = render_summary(run_ts, summary)
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(report + "\n")

    if not dry_run:
        append_csv(DATA_DIR / "observations.csv", OBS_FIELDS, obs_rows)
        append_csv(DATA_DIR / "runs.csv", RUN_FIELDS, run_rows)
        write_csv(DATA_DIR / "banner_catalog.csv", CAT_FIELDS,
                  sorted(catalog.values(), key=lambda r: (r["placement"], int(r["banner_id"]))))

    if ok_placements == 0:
        print("CHYBA: žádný placement nevrátil data (blokace IP? změna API?)", file=sys.stderr)
        return 1
    # Jeden rozbitý placement nesmí projít potichu: chyba/prázdná odpověď 2 běhy po sobě => běh selže
    # (GitHub pošle e-mail o neúspěšném workflow). Data se i tak commitnou.
    persistent = [r["placement"] for r in run_rows
                  if r["status"] in PROBLEM_STATUSES and last_status(prev_runs, r["placement"]) in PROBLEM_STATUSES]
    if persistent and not dry_run:
        print(f"CHYBA: placement {', '.join(persistent)} nevrací data 2 běhy po sobě "
              "(změna API? blokace?). Zkontroluj runs.csv.", file=sys.stderr)
        return 1
    return 0


def render_summary(run_ts: str, summary) -> str:
    lines = [f"## Rohlík banner monitor | {run_ts}", ""]
    unknown = set()
    for name, res, labels, status, hs in summary:
        lines.append(f"### {name} | {status} | načtení {res['samples']} | bannerů {len(res['meta'])} "
                     f"| house {hs:.0%} | saturace {'ano' if res['saturated'] else 'ne'}")
        if res["note"]:
            lines.append(f"Poznámka: {res['note']}")
        lines += ["", "| Značka | Třída | Formát | Seen rate |", "|---|---|---|---|"]
        rows = sorted(res["meta"].items(), key=lambda kv: -res["counts"][kv[0]])
        for bid, nb in rows:
            brand, cls = labels[bid]
            if cls == "unknown":
                unknown.add(f"{brand} ({nb['link']})")
            lines.append(f"| {brand} | {cls} | {nb['format']} | {res['counts'][bid] / max(res['samples'], 1):.0%} |")
        lines.append("")
    if unknown:
        lines += ["### K ručnímu doplnění do config/overrides.csv", ""] + [f"- {u}" for u in sorted(unknown)]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Rohlík banner monitor")
    ap.add_argument("--placements", default=",".join(PLACEMENTS), help="čárkou oddělený seznam")
    ap.add_argument("--quick", action="store_true", help="rychlý test: max 5 načtení na placement")
    ap.add_argument("--dry-run", action="store_true", help="nic nezapisovat")
    ap.add_argument("--force", action="store_true", help="spustit i mimo časové okno / když okno už proběhlo")
    a = ap.parse_args()
    names = [p.strip() for p in a.placements.split(",") if p.strip()]
    bad = [p for p in names if p not in PLACEMENTS]
    if bad:
        ap.error(f"neznámý placement: {bad}")
    sys.exit(run(names, quick=a.quick, dry_run=a.dry_run, force=a.force))


if __name__ == "__main__":
    main()
