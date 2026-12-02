"""Testy bez sítě: fixtures podle struktury odpovědí naměřené 30. 11. 2026."""
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import monitor  # noqa: E402


def banner(i, link, pids, video=False, pixel=False):
    b = {
        "id": i, "link": link, "linkType": "default",
        "image": {"path": f"https://cdn.rohlik.cz/smp/{i}/banner/image/x.jpg", "alt": "null - null", "updatedAt": None},
        "trackingCode": "not set", "impressionId": "abc", "productIds": pids, "impressions": [],
        "standardBannerImage": {"path": f"https://cdn.rohlik.cz/smp/{i}/banner/image/y.jpg"},
    }
    if video:
        b["videoUrl"] = f"https://cdn.rohlik.cz/smp/{i}/final/video.mp4"
    if pixel:
        b["trackingPixel"] = "https://example.com/px"
    return b


POOL = [
    banner(80607, "https://www.rohlik.cz/tema/norsky-losos-micro", [], video=True),
    banner(79966, "https://www.visa.cz/platte/", [], pixel=True),
    banner(80204, "https://www.novonordisk.cz/obesity", []),
    banner(79211, "https://www.rohlik.cz/tema/product-page-79211", [111]),
    banner(77842, "https://www.rohlik.cz/tema/product-page-77842", [222, 223]),
    banner(72339, "https://www.rohlik.cz/1481948", [333]),
    banner(80458, "https://www.rohlik.cz/tema/neznama-microsite", []),
]
BRANDS = {111: "Ponnath", 222: "Mattoni", 223: "Mattoni", 333: "Kitchin"}


def fake_hp():
    rest = random.sample(POOL[1:], 3)
    return [POOL[0]] + rest  # slot 1 = video


def fake_search():
    return monitor.dedupe(monitor.find_banners({"status": 200, "data": {"productList": [{"id": 1, "link": "/x"}],
                                                                       "mediumRectangleBanners": random.sample(POOL, 4)}}))


def cart_html(banners, compact=True):
    state = [{"dehydratedAt": 1, "state": {"data": {"cartId": None, "items": {}}}, "queryKey": ["cartReview"]},
             {"dehydratedAt": 1, "state": {"data": banners, "dataUpdateCount": 1}, "queryKey": ["cartReviewBanners"]}]
    return "<html><script>self.__q=" + json.dumps(state, ensure_ascii=False, separators=(",", ":") if compact else None) + "</script></html>"


def fake_cart():
    return monitor.parse_cart_html(cart_html(random.sample(POOL[3:6], 3)))


def fake_brands(pids):
    return {p: BRANDS[p] for p in pids if p in BRANDS}


def test_click_type():
    assert monitor.click_type("https://www.rohlik.cz/tema/product-page-1") == "product_page"
    assert monitor.click_type("https://www.rohlik.cz/tema/milka-vanoce-2026") == "microsite"
    assert monitor.click_type("https://www.rohlik.cz/1481948") == "product"
    assert monitor.click_type("https://www.rohlik.cz/1481948-kitchin-ocet") == "product"
    assert monitor.click_type("https://www.aeg.cz/x") == "external"
    assert monitor.click_type("/cenove-trhaky") == "other"


def test_cart_parser_targets_right_query():
    for compact in (True, False):
        got = monitor.parse_cart_html(cart_html([POOL[3], POOL[4]], compact))
        assert [b["id"] for b in got] == [79211, 77842]


def test_empty_responses_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    rc = monitor.run(["cart_review"], fetchers={"cart_review": lambda: []}, brand_fetcher=fake_brands, sleep=lambda s: None, force=True)
    assert rc == 1
    assert monitor.read_csv(tmp_path / "runs.csv")[0]["status"] == "empty"


def test_classification():
    house = monitor.load_house_brands()
    ov = monitor.load_overrides()
    c = lambda b: monitor.classify(monitor.normalize(b), BRANDS, house, ov)
    assert c(POOL[0]) == ("Norský losos (Norwegian Seafood Council)", "near-endemic")
    assert c(POOL[1]) == ("Visa", "non-endemic")
    assert c(POOL[3]) == ("Ponnath", "endemic")
    assert c(POOL[5]) == ("Kitchin", "house")
    assert c(POOL[6]) == ("microsite:neznama-microsite", "unknown")
    assert c(banner(1, "https://www.example-bank.cz/x", [])) == ("example-bank.cz", "non-endemic")


def test_full_run(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    random.seed(1)
    fetchers = {"homepage": fake_hp, "search_btf": fake_search, "cart_review": fake_cart}
    rc = monitor.run(list(fetchers), fetchers=fetchers, brand_fetcher=fake_brands, sleep=lambda s: None, force=True)
    assert rc == 0
    obs = monitor.read_csv(tmp_path / "observations.csv")
    runs = monitor.read_csv(tmp_path / "runs.csv")
    cat = monitor.read_csv(tmp_path / "banner_catalog.csv")
    assert len(runs) == 3
    hp = [r for r in obs if r["placement"] == "homepage"]
    losos = next(r for r in hp if r["banner_id"] == "80607")
    assert losos["format"] == "video" and losos["slot1"] == losos["samples"]
    assert {r["status"] for r in runs} == {"ok"}
    # cart pool obsahuje i Kitchin (house), ale ne jen house => ne fallback
    assert any(r["advertiser_class"] == "house" for r in obs)
    assert len(cat) == len({(r["banner_id"]) for r in obs})
    # druhý běh: katalog se použije jako cache, first_seen zůstane
    rc = monitor.run(["homepage"], fetchers=fetchers, brand_fetcher=lambda p: {}, sleep=lambda s: None, force=True)
    cat2 = {r["banner_id"]: r for r in monitor.read_csv(tmp_path / "banner_catalog.csv")}
    assert cat2["79211"]["brand"] == "Ponnath"


def test_fallback_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    only_house = lambda: [POOL[5]]
    rc = monitor.run(["homepage"], fetchers={"homepage": only_house}, brand_fetcher=fake_brands, sleep=lambda s: None, force=True)
    assert rc == 0
    runs = monitor.read_csv(tmp_path / "runs.csv")
    assert runs[0]["status"] == "fallback"


def test_all_fail_returns_1(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)

    def boom():
        raise monitor.FetchError("HTTP 403 na / (pravděpodobně Cloudflare/bot ochrana)")
    rc = monitor.run(["homepage"], fetchers={"homepage": boom}, brand_fetcher=fake_brands, sleep=lambda s: None, force=True)
    assert rc == 1
    assert monitor.read_csv(tmp_path / "runs.csv")[0]["status"] == "error"


def test_windows_and_skip(tmp_path, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    tz = monitor.TZ
    assert monitor.run_slot(datetime(2026, 12, 1, 9, 45, tzinfo=tz)) == "rano"
    assert monitor.run_slot(datetime(2026, 12, 1, 11, 5, tzinfo=tz)) is None
    assert monitor.run_slot(datetime(2026, 12, 1, 13, 0, tzinfo=tz)) == "poledne"
    assert monitor.run_slot(datetime(2026, 12, 1, 21, 59, tzinfo=tz)) == "vecer"
    calls = []
    def hp():
        calls.append(1); return [POOL[1], POOL[3]]
    kw = dict(fetchers={"homepage": hp}, brand_fetcher=fake_brands, sleep=lambda s: None)
    # mimo okno: nic
    assert monitor.run(["homepage"], now=datetime(2026, 12, 1, 11, 5, tzinfo=tz), **kw) == 0 and not calls
    # v okně: běh
    assert monitor.run(["homepage"], now=datetime(2026, 12, 1, 8, 10, tzinfo=tz), **kw) == 0 and calls
    n = len(calls)
    # stejné okno znovu: skip
    assert monitor.run(["homepage"], now=datetime(2026, 12, 1, 9, 10, tzinfo=tz), **kw) == 0 and len(calls) == n
    runs = monitor.read_csv(tmp_path / "runs.csv")
    assert runs[0]["run_slot"] == "rano"
    # další okno: běh
    monitor.run(["homepage"], now=datetime(2026, 12, 1, 12, 20, tzinfo=tz), **kw)
    assert len(calls) > n


def test_domain_matches_known_brand():
    house = monitor.load_house_brands()
    known = monitor.known_brands({
        "1": {"brand": "Milka", "advertiser_class": "endemic", "click_type": "microsite"},
        "2": {"brand": "Nestlé", "advertiser_class": "endemic", "click_type": "product_page"},
        "3": {"brand": "aeg.cz", "advertiser_class": "non-endemic", "click_type": "external"},
    })
    c = lambda link: monitor.classify(monitor.normalize(banner(5, link, [])), {}, house, [], known)
    assert c("https://www.milka.cz/vanoce?utm_source=rohlik") == ("Milka", "endemic")
    assert c("https://www.nestle.cz/akce") == ("Nestlé", "endemic")
    assert c("https://www.example-bank.cz/x") == ("example-bank.cz", "non-endemic")
    assert c("https://xy.cz/") == ("xy.cz", "non-endemic")  # krátké labely se neporovnávají


def test_one_placement_broken_twice_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "DATA_DIR", tmp_path)
    fetchers = {"homepage": lambda: [POOL[1], POOL[3]], "cart_review": lambda: []}
    kw = dict(fetchers=fetchers, brand_fetcher=fake_brands, sleep=lambda s: None, force=True)
    assert monitor.run(list(fetchers), **kw) == 0  # 1. výpadek: jen se zapíše
    assert monitor.run(list(fetchers), **kw) == 1  # 2. výpadek po sobě: běh selže
    assert len(monitor.read_csv(tmp_path / "runs.csv")) == 4  # data se zapsala i tak
    fetchers["cart_review"] = lambda: [POOL[3]]
    assert monitor.run(list(fetchers), **kw) == 0  # zotavení
