import json
from datetime import timedelta
from pathlib import Path

import httpx
import openpyxl
import pytest
import respx

from bomprice import report
from bomprice.bom import clean_mpn, read_bom
from bomprice.config import Settings
from bomprice.db import DB, utcnow
from bomprice.models import Offer, PriceBreak, best_offer, mpn_key, prefer_authorized
from bomprice.providers import DigiKey, Mouser, Nexar
from bomprice.providers.base import parse_lead_weeks, parse_price
from bomprice.service import PriceService

SAMPLE_BOM = Path(__file__).resolve().parents[1] / "V_3.0.1_1_BOM.xlsx"


@pytest.fixture
def settings(tmp_path):
    return Settings(digikey_client_id="id", digikey_client_secret="dksecret", mouser_api_key="MKEY",
                    nexar_client_id="nid", nexar_client_secret="nsecret", db_path=tmp_path / "t.sqlite",
                    throttle=False, digikey_site="LT")


# --- parsing helpers --------------------------------------------------------
@pytest.mark.parametrize("text,cur,val", [
    ("1,23 €", "EUR", 1.23), ("0,123 €", "EUR", 0.123), ("1.234,56 €", "EUR", 1234.56),
    ("$1,234.56", "USD", 1234.56), ("$1,234", "USD", 1234.0), ("€16.23", "EUR", 16.23), ("", "EUR", None),
])
def test_parse_price(text, cur, val):
    assert parse_price(text, cur) == val


def test_parse_lead():
    assert parse_lead_weeks("84 Days") == 12.0
    assert parse_lead_weeks("16") == 16.0
    assert parse_lead_weeks("10 Weeks") == 10.0
    assert parse_lead_weeks(None) is None


def test_price_for_breaks_moq_mult():
    o = Offer("x", "X", "P", moq=10, mult=5, currency="EUR",
              breaks=[PriceBreak(10, 1.0), PriceBreak(100, 0.5)])
    assert o.price_for(1) == (10, 1.0)
    assert o.price_for(12) == (15, 1.0)
    assert o.price_for(100) == (100, 0.5)


def test_best_offer_prefers_stock_and_currency():
    cheap_no_stock = Offer("a", "A", "P", stock=0, currency="EUR", breaks=[PriceBreak(1, 0.1)])
    stocked = Offer("b", "B", "P", stock=100, currency="EUR", breaks=[PriceBreak(1, 0.2)])
    usd = Offer("c", "C", "P", stock=100, currency="USD", breaks=[PriceBreak(1, 0.01)])
    assert best_offer([cheap_no_stock, stocked, usd], 10, "EUR")[0] is stocked


# --- BOM --------------------------------------------------------------------
def test_clean_mpn():
    assert clean_mpn('CS1005X7R103K500NR 7"REEL') == "CS1005X7R103K500NR"
    assert clean_mpn("TJA1051TK/3,118") == "TJA1051TK/3,118"


def test_generic_bom(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Title row"])
    ws.append(["Comment", "Designator", "Manufacturer 1", "Manufacturer Part Number 1", "Quantity"])
    ws.append(["100n", "C1, C2", "Murata", "GRM155R71C104KA88D", 2])
    ws.append(["100n", "C3", "Murata", "GRM155R71C104KA88D", 1])
    ws.append(["TP", "TP1", "", "", 1])
    p = tmp_path / "b.xlsx"
    wb.save(p)
    b = read_bom(p)
    assert len(b.lines) == 1 and b.lines[0].qty == 3 and b.lines[0].designators == ["C1", "C2", "C3"]
    assert len(b.no_mpn) == 1


@pytest.mark.skipif(not SAMPLE_BOM.exists(), reason="sample BOM not present")
def test_sample_bom():
    b = read_bom(SAMPLE_BOM)
    assert b.columns["mpn"] == "Manufacturer Part Number"  # not the internal 'Part Number'
    keys = {l.key for l in b.lines}
    assert "STM32H743VIH6" in keys
    assert "CS1005X7R103K500NR" in keys
    assert all(l.qty > 0 for l in b.lines)


# --- providers (mocked HTTP) -------------------------------------------------
DK_PRODUCT = {
    "Product": {
        "ManufacturerProductNumber": "STM32H743VIH6",
        "Manufacturer": {"Name": "STMicroelectronics"},
        "Description": {"ProductDescription": "IC MCU 32BIT 2MB FLASH 100TFBGA"},
        "ProductUrl": "https://www.digikey.lt/x",
        "ManufacturerLeadWeeks": "16",
        "ProductStatus": {"Status": "Active"},
        "QuantityAvailable": 500,
        "ProductVariations": [
            {"DigiKeyProductNumber": "497-STM32H743VIH6-ND", "PackageType": {"Name": "Tray"},
             "QuantityAvailableforPackageType": 500, "MinimumOrderQuantity": 1,
             "StandardPricing": [{"BreakQuantity": 1, "UnitPrice": 16.5}, {"BreakQuantity": 10, "UnitPrice": 15.0}]},
            {"DigiKeyProductNumber": "497-X-DKR", "PackageType": {"Name": "Digi-Reel®"},
             "QuantityAvailableforPackageType": 0, "StandardPricing": []},
        ],
    },
    "SearchLocaleUsed": {"Site": "LT", "Language": "en", "Currency": "EUR"},
}


@respx.mock
def test_digikey(settings):
    respx.post("https://api.digikey.com/v1/oauth2/token").respond(json={"access_token": "t", "expires_in": 599})
    route = respx.get(url__regex=r".*/products/v4/search/STM32H743VIH6/productdetails").respond(json=DK_PRODUCT)
    dk = DigiKey(settings, httpx.Client())
    got = dk.fetch_batch(["STM32H743VIH6"])["STM32H743VIH6"]
    assert len(got) == 1 and got[0].dist_pn == "497-STM32H743VIH6-ND"
    assert got[0].price_for(10) == (10, 15.0) and got[0].lead_weeks == 16 and got[0].currency == "EUR"
    assert route.calls[0].request.headers["X-DIGIKEY-Locale-Site"] == "LT"
    assert dk.calls == 1


@respx.mock
def test_digikey_prefix_fallback(settings):
    respx.post("https://api.digikey.com/v1/oauth2/token").respond(json={"access_token": "t", "expires_in": 599})
    respx.get(url__regex=r".*/productdetails").respond(404, json={})
    p = dict(DK_PRODUCT["Product"], ManufacturerProductNumber="GRM32EC72A106KE05K")
    respx.post(url__regex=r".*/search/keyword").respond(json={"Products": [p], "ExactMatches": []})
    got = DigiKey(settings, httpx.Client()).fetch_batch(["GRM32EC72A106KE05"])
    assert got["GRM32EC72A106KE05"][0].mpn == "GRM32EC72A106KE05K"


MOUSER_RESP = {"Errors": [], "SearchResults": {"NumberOfResult": 1, "Parts": [{
    "ManufacturerPartNumber": "STM32H743VIH6", "Manufacturer": "STMicroelectronics",
    "MouserPartNumber": "511-STM32H743VIH6", "Availability": "1,234 In Stock", "AvailabilityInStock": "1234",
    "LeadTime": "84 Days", "LifecycleStatus": None, "Min": "1", "Mult": "1",
    "PriceBreaks": [{"Quantity": 1, "Price": "17,10 €", "Currency": "EUR"},
                    {"Quantity": 10, "Price": "15,90 €", "Currency": "EUR"}],
    "ProductDetailUrl": "https://eu.mouser.com/x", "Description": "ARM MCU"}]}}


@respx.mock
def test_mouser(settings):
    route = respx.post("https://api.mouser.com/api/v1/search/partnumber").respond(json=MOUSER_RESP)
    m = Mouser(settings, httpx.Client())
    got = m.fetch_batch(["STM32H743VIH6", "NOPE123"])
    assert got["NOPE123"] == []
    o = got["STM32H743VIH6"][0]
    assert (o.stock, o.lead_weeks, o.price_for(10)) == (1234, 12.0, (10, 15.9))
    body = route.calls[0].request.content.decode()
    assert "STM32H743VIH6|NOPE123" in body and m.calls == 1


NEXAR_RESP = {"data": {"supMultiMatch": [{"reference": "STM32H743VIH6", "parts": [{
    "mpn": "STM32H743VIH6", "manufacturer": {"name": "STMicroelectronics"}, "shortDescription": "MCU",
    "octopartUrl": "https://octopart.com/x", "sellers": [
        {"company": {"name": "TME"}, "offers": [{"sku": "STM32H743VIH6", "inventoryLevel": 40, "moq": 1,
         "orderMultiple": 1, "factoryLeadDays": 98, "packaging": "Tray", "clickUrl": "https://tme/x",
         "prices": [{"quantity": 1, "price": 18.0, "currency": "USD", "convertedPrice": 15.5, "convertedCurrency": "EUR"}]}]},
    ]}]}]}}


@respx.mock
def test_nexar(settings):
    respx.post("https://identity.nexar.com/connect/token").respond(json={"access_token": "t", "expires_in": 3600})
    respx.post("https://api.nexar.com/graphql").respond(json=NEXAR_RESP)
    n = Nexar(settings, httpx.Client())
    o = n.fetch_batch(["STM32H743VIH6"])["STM32H743VIH6"][0]
    assert (o.seller, o.currency, o.price_for(1), o.lead_weeks) == ("TME", "EUR", (1, 15.5), 14.0)
    assert n.calls == 1


# --- service: cache, budget, errors -------------------------------------------
class FakeProvider(DigiKey):
    name = "fake"
    batch_size = 2

    def __init__(self, settings, budget=100, fail=False):
        super().__init__(settings, None)
        self.budget, self.fail, self.requests = budget, fail, []

    @property
    def daily_budget(self):
        return self.budget

    def estimate_calls(self, batch):
        return 1

    def fetch_batch(self, mpns):
        self.calls += 1
        self.requests.append(list(mpns))
        if self.fail:
            raise RuntimeError("boom dksecret")
        return {mpn_key(m): [Offer("fake", "Fake", m, stock=10, currency="EUR", breaks=[PriceBreak(1, 1.0)])]
                for m in mpns if m != "MISSING"}


def test_cache_first(settings):
    fp = FakeProvider(settings)
    svc = PriceService(settings, DB(settings.db_path), [fp])
    r1 = svc.lookup(["A", "B", "MISSING"])
    assert r1.calls == {"fake": 2} and r1.status["MISSING"]["fake"] == "missing"
    r2 = svc.lookup(["a", "B", "MISSING"])
    assert r2.calls == {"fake": 0} and r2.status["A"]["fake"] == "cached"
    assert len(r2.offers["A"]) == 1
    svc.lookup(["A"], refresh=True)
    assert fp.requests[-1] == ["A"]
    assert svc.db.calls_today("fake") == 3


def test_budget_and_stale(settings):
    db = DB(settings.db_path)
    db.save_fetch("fake", "A", [Offer("fake", "Fake", "A", breaks=[PriceBreak(1, 2.0)])], utcnow() - timedelta(days=3))
    db.add_calls("fake", 5)
    fp = FakeProvider(settings, budget=5)
    res = PriceService(settings, db, [fp]).lookup(["A", "B"])
    assert fp.requests == []
    assert res.status["A"]["fake"] == "stale" and res.offers["A"][0].breaks[0].unit_price == 2.0
    assert any("budget" in w for w in res.warnings)


def test_errors_are_redacted(settings):
    res = PriceService(settings, DB(settings.db_path), [FakeProvider(settings, fail=True)]).lookup(["A"])
    assert res.status["A"]["fake"] == "error"
    assert "dksecret" not in " ".join(res.warnings) and "***" in res.warnings[0]


def test_changes(settings):
    db = DB(settings.db_path)
    old = utcnow() - timedelta(days=8)
    db.save_fetch("digikey", "A", [Offer("digikey", "DigiKey", "A", stock=100, lifecycle="Active",
                                         currency="EUR", breaks=[PriceBreak(1, 1.0)])], old)
    db.save_fetch("digikey", "A", [Offer("digikey", "DigiKey", "A", stock=0, lifecycle="Obsolete",
                                         currency="EUR", breaks=[PriceBreak(1, 1.3)])])
    alerts = report.changes(db, ["A"], 7, 1, "EUR", 10)
    text = " ".join(alerts[0]["changes"])
    assert "+30%" in text and "stock 100 -> 0" in text and "Obsolete" in text


# --- behaviour added after the first live run ---------------------------------
from bomprice.models import same_manufacturer
from bomprice.providers.base import AuthError
from bomprice.providers.mouser import parse_part, sellable


def test_mouser_skips_unsellable_and_reads_incoming():
    assert not sellable({"MouserPartNumber": "N/A"})
    assert not sellable({"MouserPartNumber": "833-X", "PriceBreaks": [],
                         "RestrictionMessage": "Mouser does not presently sell this product in your region."})
    o = parse_part({"ManufacturerPartNumber": "X", "MouserPartNumber": "511-X", "AvailabilityInStock": "0",
                    "LeadTime": "0 Days", "AvailabilityOnOrder": [{"Quantity": 10616, "Date": "2026-12-21T00:00:00"}]})
    assert o.lead_weeks is None and o.note == "10616 due 2026-12-21"


def test_same_manufacturer():
    assert same_manufacturer("ST Microelectronics", "STMicroelectronics")
    assert same_manufacturer("Murata Electronics", "Murata")
    assert same_manufacturer("NXP USA Inc.", "NXP Semiconductors")
    assert not same_manufacturer("Bourns Inc.", "Taiwan Semiconductor")
    assert not same_manufacturer("Taiwan Semiconductor", "Littelfuse")


def test_auth_error_stops_provider(settings):
    class Bad(FakeProvider):
        def fetch_batch(self, mpns):
            self.requests.append(mpns)
            raise AuthError("bad key")
    bp = Bad(settings)
    res = PriceService(settings, DB(settings.db_path), [bp]).lookup(["A", "B", "C", "D"])
    assert len(bp.requests) == 1 and len(res.warnings) == 1


@respx.mock
def test_mouser_retries_flaky_replies(settings):
    route = respx.post("https://api.mouser.com/api/v1/search/partnumber").mock(side_effect=[
        httpx.Response(503, text="<html>err</html>"), httpx.Response(200, text=""), httpx.Response(200, json=MOUSER_RESP)])
    m = Mouser(settings, httpx.Client())
    assert m.fetch_batch(["STM32H743VIH6"])["STM32H743VIH6"][0].stock == 1234
    assert route.call_count == 3 and m.calls == 3


@respx.mock
def test_digikey_ambiguous_prefix_picks_best_stocked(settings):
    respx.post("https://api.digikey.com/v1/oauth2/token").respond(json={"access_token": "t", "expires_in": 599})
    respx.get(url__regex=r".*/productdetails").respond(404, json={})
    base = DK_PRODUCT["Product"]
    k = dict(base, ManufacturerProductNumber="GRM32EC72A106KE05K")
    l = dict(base, ManufacturerProductNumber="GRM32EC72A106KE05L", ProductVariations=[
        dict(base["ProductVariations"][0], QuantityAvailableforPackageType=0)])
    respx.post(url__regex=r".*/search/keyword").respond(json={"Products": [l, k]})
    o = DigiKey(settings, httpx.Client()).fetch_batch(["GRM32EC72A106KE05"])["GRM32EC72A106KE05"][0]
    assert o.mpn == "GRM32EC72A106KE05K" and "GRM32EC72A106KE05L" in o.note


@respx.mock
def test_nexar_plan_limit_stops_provider(settings):
    respx.post("https://identity.nexar.com/connect/token").respond(json={"access_token": "t", "expires_in": 3600})
    respx.post("https://api.nexar.com/graphql").respond(json={"errors": [
        {"message": "You have exceeded your part limit of 0. Please upgrade your plan."}]})
    with pytest.raises(AuthError):
        Nexar(settings, httpx.Client()).fetch_batch(["X"])


@respx.mock
def test_nexar_unauthorized_sellers_marked_and_deprioritised(settings):
    resp = {"data": {"supMultiMatch": [{"reference": "SPL06-001", "parts": [{
        "mpn": "SPL06-001", "manufacturer": {"name": "Goertek"}, "sellers": [
            {"isAuthorized": False, "company": {"name": "Broker"}, "offers": [{"sku": "b", "inventoryLevel": 500,
             "prices": [{"quantity": 1, "price": 0.5, "currency": "EUR"}]}]},
            {"isAuthorized": True, "company": {"name": "LCSC"}, "offers": [{"sku": "C1", "inventoryLevel": 500,
             "prices": [{"quantity": 1, "price": 0.9, "currency": "EUR"}]}]}]}]}]}}
    respx.post("https://identity.nexar.com/connect/token").respond(json={"access_token": "t", "expires_in": 3600})
    route = respx.post("https://api.nexar.com/graphql").respond(json=resp)
    offers = Nexar(settings, httpx.Client()).fetch_batch(["SPL06-001"])["SPL06-001"]
    assert json.loads(route.calls[0].request.content)["variables"]["authorizedOnly"] is False
    broker = next(o for o in offers if o.seller == "Broker")
    assert broker.note == "unauthorized seller"
    assert best_offer(prefer_authorized(offers), 10, "EUR")[0].seller == "LCSC"
    assert best_offer(prefer_authorized([broker]), 10, "EUR")[0] is broker


# --- progress, cancel and thread safety (used by the GUI) ---------------------
def test_lookup_reports_progress(settings):
    fp = FakeProvider(settings)
    svc = PriceService(settings, DB(settings.db_path), [fp])
    svc.db.save_fetch("fake", "A", [Offer("fake", "Fake", "A", breaks=[PriceBreak(1, 1.0)])])  # cached
    seen = []
    svc.lookup(["A", "B", "C"], on_progress=lambda d, t, m: seen.append((d, t, m)))
    assert seen[0] == (0, 3, "")
    assert [s[0] for s in seen[1:]] == [1, 2, 3] and all(s[1] == 3 for s in seen)
    assert {s[2] for s in seen[1:]} == {"A", "B", "C"}


def test_lookup_without_callbacks_unchanged(settings):
    res = PriceService(settings, DB(settings.db_path), [FakeProvider(settings)]).lookup(["A"])
    assert res.cancelled is False and res.status["A"]["fake"] == "fresh"


def test_lookup_cancel_stops_api_calls(settings):
    db = DB(settings.db_path)
    db.save_fetch("fake", "C", [Offer("fake", "Fake", "C", breaks=[PriceBreak(1, 3.0)])], utcnow() - timedelta(days=3))
    fp = FakeProvider(settings)
    svc = PriceService(settings, db, [fp])
    progress = []
    res = svc.lookup(["A", "B", "C", "D"], on_progress=lambda d, t, m: progress.append(d),
                     cancel=lambda: len(fp.requests) >= 1)
    assert fp.requests == [["A", "B"]]  # FakeProvider batches 2 parts per request
    assert res.cancelled and any("Cancelled" in w for w in res.warnings)
    assert res.status["A"]["fake"] == "fresh" and res.status["B"]["fake"] == "fresh"
    assert res.status["D"]["fake"] == "cancelled"
    assert res.status["C"]["fake"] == "stale" and res.offers["C"][0].breaks[0].unit_price == 3.0
    assert progress[-1] == 4  # the bar still reaches the end


def test_db_is_thread_safe_and_wal(settings):
    import threading
    db = DB(settings.db_path)
    assert db.journal_mode().lower() == "wal"
    errors = []

    def work(n):
        try:
            for i in range(20):
                db.save_fetch("t", f"P{n}", [Offer("t", "T", f"P{n}", breaks=[PriceBreak(1, float(i))])])
                db.add_calls("t", 1)
                assert db.latest_fetch("t", f"P{n}").offers[0].mpn == f"P{n}"
        except Exception as e:  # pragma: no cover - surfaced by the assert below
            errors.append(e)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert db.calls_today("t") == 160
    assert len(db.history("P3")) == 20


def test_service_lookup_from_worker_thread(settings):
    """The GUI runs lookups in run.io_bound's thread pool; the DB was created on another thread."""
    from concurrent.futures import ThreadPoolExecutor
    svc = PriceService(settings, DB(settings.db_path), [FakeProvider(settings)])
    with ThreadPoolExecutor(2) as ex:
        a, b = ex.submit(svc.lookup, ["A"]).result(), ex.submit(svc.lookup, ["A"]).result()
    assert a.status["A"]["fake"] == "fresh" and b.status["A"]["fake"] == "cached"
