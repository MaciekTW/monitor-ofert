# -*- coding: utf-8 -*-
"""Testy kontraktów Gratka — prawdziwe zapytania do API GraphQL, z którego
korzysta src/monitor_ofert.py. Sprawdzają, czy API odpowiada i czy odpowiedzi
mają pola, na których opierają się decode_gratka, gratka_page, fetch_*_gratka,
fetch_gratka_detail oraz parse_offer_gratka."""

from __future__ import annotations

from urllib.parse import urlparse

import pytest

import dedup
import monitor_ofert as m
from tests.contract.helpers import assert_all, assert_some, dig, fetch, post_json

SEARCH_URL = m.GratkaSource.default_url


def gql(query: str, variables: dict) -> dict:
    """Zapytanie tym samym adresem i nagłówkami, których używa skrypt.
    Celowo bez ponawiania z gratka_gql — test ma zobaczyć faktyczną odpowiedź."""
    resp = post_json(m.API_GRATKA, {"query": query, "variables": variables}, headers=m.GRA_HEADERS)
    assert resp.status_code == 200, f"{m.API_GRATKA}: HTTP {resp.status_code}"
    body = resp.json()
    assert not body.get("errors"), f"API zwróciło błędy: {body['errors']}"
    return body.get("data") or {}


def search(**extra) -> dict:
    """Strona wyników w postaci, jakiej używa gratka_page; zwraca properties."""
    data = gql(m.GRA_SEARCH_QUERY, {"url": m.gratka_path(SEARCH_URL, **extra)})
    return dig(data, "searchProperties.properties")


def nodes_of(properties: dict) -> list[dict]:
    items = dig(properties, "nodes")
    assert isinstance(items, list) and items, "nodes jest puste albo nie jest listą"
    return items


def price_of(node: dict):
    return (node.get("price") or {}).get("amount")


@pytest.fixture(scope="module")
def properties() -> dict:
    return search()


@pytest.fixture(scope="module")
def nodes(properties) -> list[dict]:
    return nodes_of(properties)


@pytest.fixture(scope="module")
def detail(nodes) -> dict:
    """Szczegóły pierwszej oferty, która ma adres — tak jak fetch_gratka_detail."""
    path = next(n["url"] for n in nodes if n.get("url"))
    return dig(gql(m.GRA_DETAIL_QUERY, {"url": path}), "getProperty")


# ------------------------------------------------- adres wyszukiwania (decode)


def test_decode_reads_search_parameters():
    """prepare() sprawdza po tym, czy adres w ogóle jest wyszukiwaniem ofert."""
    info = dig(gql(m.GRA_DECODE_QUERY, {"url": m.gratka_path(SEARCH_URL)}), "decodeListingUrl")
    params = dig(info, "listingParameters.searchParameters")
    assert params.get("transaction") in m._GRA_TRANSACTION, (
        f"nieznana transakcja: {params.get('transaction')!r}"
    )
    kinds = params.get("type")
    assert isinstance(kinds, list) and kinds, f"brak typu nieruchomości: {kinds!r}"
    names = [loc.get("name") for loc in dig(info, "listingParameters.locations")]
    assert "Kraków" in names, f"adres domyślnego wyszukiwania nie wskazuje Krakowa: {names}"


def test_decode_reports_total_count():
    """Deklarowana liczba ofert steruje liczbą stron do pobrania."""
    info = dig(gql(m.GRA_DECODE_QUERY, {"url": m.gratka_path(SEARCH_URL)}), "decodeListingUrl")
    total = dig(info, "totalCount")
    assert isinstance(total, int) and total > 0, f"totalCount = {total!r}"


@pytest.mark.parametrize("place", ["miasto-ktorego-nie-ma", "krakow/nie-ma-takiej-dzielnicy"])
def test_decode_rejects_nonsense_url(place):
    """Zły adres ma skończyć się błędem, a nie pobieraniem ofert z całej Polski.
    API nie zgłasza nieznanej miejscowości — pomija ją w zwróconym adresie
    i po tym decode_gratka ją wykrywa."""
    with pytest.raises(RuntimeError, match="nie rozpoznaje|nie zwróciła parametrów"):
        m.decode_gratka(f"https://gratka.pl/nieruchomosci/mieszkania/{place}", 0)


@pytest.mark.parametrize("path", ["krakow/", "krakow/sprzedaz", "krakow/wynajem", "krakow/podgorze"])
def test_decode_accepts_valid_url(path):
    """Kontrola pominiętych członów adresu nie może odrzucać poprawnych wyszukiwań."""
    assert m.decode_gratka(f"https://gratka.pl/nieruchomosci/mieszkania/{path}", 0)


# ---------------------------------------------------------- strona wyników


def test_search_total_count(properties):
    total = dig(properties, "totalCount")
    assert isinstance(total, int) and total > 0, f"totalCount = {total!r}"


def test_search_page_size_matches_constant(nodes):
    assert len(nodes) == m.GRA_PAGE, (
        f"strona wyników ma {len(nodes)} ofert, a GRA_PAGE = {m.GRA_PAGE} "
        "(od tego zależy liczba pobieranych stron)"
    )


def test_search_page_parameter_returns_next_page(nodes):
    next_ids = {n["idOnFrontend"] for n in nodes_of(search(page=2))}
    first_ids = {n["idOnFrontend"] for n in nodes}
    assert len(next_ids & first_ids) < len(next_ids) / 2, (
        "parametr page nie przesuwa wyników — druga strona powtarza pierwszą"
    )


def test_search_serves_pages_up_to_max(properties):
    """fetch_all_gratka zakłada, że API wydaje GRA_MAX_PAGES stron jednego
    zapytania — i ani jednej więcej. Gdyby limit spadł, fetch_all_gratka
    i tak to wykryje (niepełny przedział → dzielenie), ale będzie marnować
    zapytania; gdyby wzrósł, warto podnieść stałą."""
    total = dig(properties, "totalCount")
    if total <= m.GRA_MAX_PAGES * m.GRA_PAGE:
        pytest.skip(f"za mało wyników ({total}), żeby sięgnąć limitu stron")
    assert nodes_of(search(page=m.GRA_MAX_PAGES)), (
        f"strona {m.GRA_MAX_PAGES} jest pusta — API ucina głębiej niż GRA_MAX_PAGES"
    )
    assert not (search(page=m.GRA_MAX_PAGES + 1).get("nodes") or []), (
        f"strona {m.GRA_MAX_PAGES + 1} nie jest pusta — limit stron wzrósł, podnieś GRA_MAX_PAGES"
    )


def test_search_price_ranges_cover_total(properties):
    """Dzielenie na przedziały cen ma sens tylko, jeśli przedziały razem
    obejmują całe wyszukiwanie — także oferty bez ceny na liście
    („zapytaj o cenę”), które Gratka filtruje po cenie ukrytej."""
    total = dig(properties, "totalCount")
    pivot = 800_000
    below = dig(search(**{m.GRA_PRICE_MAX: pivot}), "totalCount")
    above = dig(search(**{m.GRA_PRICE_MIN: pivot}), "totalCount")
    assert below < total and above < total, "filtr ceny nie zawęża wyników"
    assert below + above >= total * 0.98, (
        f"przedziały do i od {pivot} zł obejmują {below} + {above} ofert z {total}"
    )


def test_search_newest_sort_is_applied():
    """Szybki tryb prosi o sortowanie ?sort=newest i ufa kolejności dat."""
    dates = [n.get("addedAt") for n in nodes_of(search(sort="newest"))]
    assert all(isinstance(d, str) for d in dates), f"addedAt nie zawsze jest datą: {dates[:5]}"
    assert dates == sorted(dates, reverse=True), f"oferty nie są od najnowszych: {dates[:5]}"


def test_search_price_filter_is_applied():
    """Filtry z adresu użytkownika muszą dojeżdżać do API nieprzekodowane."""
    limit = 400_000
    found = nodes_of(search(**{"cena-calkowita:max": limit}))
    above = [p for p in map(price_of, found) if m.to_float(p) and m.to_float(p) > limit]
    assert not above, f"ceny powyżej {limit}: {above[:10]}"


# ------------------------------------------- pola oferty z listy (parse_offer_gratka)


def test_node_core_fields(nodes):
    assert_all(nodes, lambda n: m._gra_id(n) is not None, "idOnFrontend (liczba)")
    assert_all(nodes, lambda n: str(n.get("url") or "").startswith("/"), "url (ścieżka oferty)")
    assert_all(nodes, lambda n: isinstance(n.get("addedAt"), str) and n["addedAt"], "addedAt")
    assert_all(nodes, lambda n: m._gra_title(n), "tytuł (advertisementText albo title + ulica)")


def test_node_prices_and_area(nodes):
    assert_some(nodes, lambda n: m.to_float(price_of(n)), "price.amount")
    assert_some(nodes, lambda n: m.to_float((n.get("priceM2") or {}).get("amount")), "priceM2.amount")
    assert_all(nodes, lambda n: m.to_float(n.get("area")), "area")


def test_node_rooms_and_floor(nodes):
    assert_some(nodes, lambda n: isinstance(n.get("numberOfRooms"), str), "numberOfRooms")
    assert_some(nodes, lambda n: m._gra_floor(n, {}) is not None, "floorFormatted zrozumiałe dla _gra_floor")


def test_node_location(nodes):
    """Mapa stoi na współrzędnych, a raport na mieście i dzielnicy."""
    assert_all(
        nodes,
        lambda n: isinstance(dig(n, "location.map.center.latitude"), (int, float)),
        "location.map.center.latitude",
    )
    assert_all(nodes, lambda n: m._gra_place(n)[0], "miasto z location.location")
    assert_some(nodes, lambda n: m._gra_place(n)[1], "dzielnica z location.location")


def test_node_seller_fields(nodes):
    """Po contact.company i development poznajemy ofertę biura/dewelopera."""
    assert_all(nodes, lambda n: "contact" in n and "development" in n, "contact i development")
    assert_some(nodes, lambda n: (n.get("contact") or {}).get("company"), "contact.company")


def test_parse_offer_fills_database_columns(nodes):
    """Kontrakt całości: oferta z listy → komplet kolumn tabeli offers."""
    offer = m.parse_offer_gratka(nodes[0])
    assert set(offer) == set(m.OFFER_COLUMNS), (
        f"brakuje: {set(m.OFFER_COLUMNS) - set(offer)}, nadmiarowe: {set(offer) - set(m.OFFER_COLUMNS)}"
    )
    assert offer["uid"].startswith("gra:") and offer["source"] == "gratka"
    assert urlparse(offer["url"]).netloc == "gratka.pl", offer["url"]
    for key in ("id", "title", "area", "lat", "lon", "city", "created_at"):
        assert offer[key] is not None, f"puste pole {key} w {offer}"


# --------------------------------------------- strona oferty (fetch_gratka_detail)


def test_detail_market_and_floor(detail):
    """Rynek jest tylko tutaj — na liście wyników go nie ma."""
    assert detail.get("marketType") in m._GRA_MARKET, f"nieznany marketType: {detail.get('marketType')!r}"
    assert isinstance(detail.get("floor"), int), f"floor nie jest liczbą: {detail.get('floor')!r}"
    assert m.to_float(detail.get("area")), f"area = {detail.get('area')!r}"


def test_detail_build_year(detail):
    """Rok budowy jest pozycją w tabelce „o budynku”, a nie osobnym polem —
    sprawdzamy kształt tej listy i to, że etykieta nadal brzmi „Rok budowy”."""
    rows = detail.get("buildingDetailedInformation")
    assert isinstance(rows, list) and rows, f"buildingDetailedInformation = {rows!r}"
    assert_all(
        rows,
        lambda r: isinstance(r, dict) and isinstance(r.get("label"), str),
        "buildingDetailedInformation[].label",
    )
    labels = [r["label"] for r in rows]
    assert "Rok budowy" in labels, f"brak pozycji „Rok budowy”; są: {labels}"
    year = next(r.get("value") for r in rows if r["label"] == "Rok budowy")
    assert m.to_year(year) is not None, f"to_year nie rozumie „{year!r}”"


def test_detail_description(detail):
    assert isinstance(detail.get("description"), str) and detail["description"], "pusty opis oferty"


def test_detail_photos(detail):
    photos = detail.get("photos")
    assert isinstance(photos, list) and photos, "oferta bez zdjęć"
    assert_all(photos, lambda p: isinstance(p.get("id"), str) and p["id"], "photos[].id")


def test_detail_photo_url_is_usable(detail):
    """Mapa pokazuje miniatury złożone z identyfikatora kadru (GRA_THUMB)."""
    photo = detail["photos"][0]
    url = m.GRA_THUMB.format(id=photo["id"], name=photo.get("name") or "zdjecie")
    resp = fetch(url, as_json=False)
    assert resp.status_code == 200, f"{url}: HTTP {resp.status_code}"
    assert resp.headers.get("content-type", "").startswith("image/"), resp.headers.get("content-type")


def test_detail_of_missing_offer_is_null():
    """Zniknięta oferta ma dać null, a nie błąd — na tym stoi obsługa 'None'."""
    data = gql(m.GRA_DETAIL_QUERY, {"url": "/nieruchomosci/mieszkanie-krakow-nieistniejace/ob/1"})
    assert data.get("getProperty") is None, "API zwróciło ofertę pod zmyślonym adresem"


# ------------------------------------------- pola dla deduplikacji (dedup.listing)


def test_node_seller_street_and_development_names(nodes):
    """Potwierdzenia reguły „cechy”: sprzedający (contact.company.name), ulica
    (location.street) i nazwa inwestycji (development.name)."""
    assert_some(
        nodes,
        lambda n: isinstance(((n.get("contact") or {}).get("company") or {}).get("name"), str),
        "contact.company.name",
    )
    assert_all(nodes, lambda n: "street" in dig(n, "location"), "location.street")
    assert_some(
        nodes, lambda n: isinstance(n["location"]["street"], str) and n["location"]["street"], "ulica"
    )
    with_development = [n for n in nodes if n.get("development")]
    assert_all(with_development, lambda n: isinstance(n["development"].get("name"), str), "development.name")
    listings = [dedup.listing(m.parse_offer_gratka(n), n, "") for n in nodes]
    assert_some(listings, lambda item: item["who"], "sprzedający po dedup.listing")
    assert_some(listings, lambda item: item["street"], "ulica po dedup.listing")
