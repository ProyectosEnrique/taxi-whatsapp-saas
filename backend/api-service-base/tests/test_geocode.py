"""Búsqueda de lugares para el bot: Places primero, sin resultados de nivel ciudad,
marca de aproximado, colonia/ciudad y búsqueda cerca del pasajero.
Google y Nominatim se simulan: no sale nada a la red."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import settings
from src.routers import whatsapp

CELAYA = (20.5236, -100.8147)
SALVATIERRA = (20.2131, -100.8806)


def _place(name, lat, lng, types, colonia="", ciudad="Celaya"):
    comps = []
    if colonia:
        comps.append({"longText": colonia, "types": ["sublocality_level_1", "sublocality", "political"]})
    if ciudad:
        comps.append({"longText": ciudad, "types": ["locality", "political"]})
    return {"displayName": {"text": name}, "formattedAddress": f"{name}, {colonia}, {ciudad}, Gto., México",
            "location": {"latitude": lat, "longitude": lng}, "types": types, "addressComponents": comps}


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.text = data, status, str(data)

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


@pytest.fixture
def google(monkeypatch):
    """Simula Places y Geocoding; guarda qué se pidió."""
    calls = {"places": [], "geocode": [], "nominatim": []}
    data = {"places": [], "places_status": 200, "geocode": [], "nominatim": []}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, url, json=None, headers=None):
            calls["places"].append(json)
            return _Resp({"places": data["places"]}, data["places_status"])

        async def get(self, url, params=None, headers=None):
            if "nominatim" in url:
                calls["nominatim"].append(params)
                return _Resp(data["nominatim"])
            calls["geocode"].append(params)
            return _Resp({"status": "OK" if data["geocode"] else "ZERO_RESULTS", "results": data["geocode"]})

    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(settings, "GOOGLE_MAPS_API_KEY", "k")
    monkeypatch.setattr(settings, "CITY_LAT", CELAYA[0])
    monkeypatch.setattr(settings, "CITY_LNG", CELAYA[1])
    monkeypatch.setattr(settings, "CITY_BBOX_DEG", 0.3)
    monkeypatch.setattr(settings, "WHATSAPP_SECRET", "")
    return calls, data


@pytest.fixture
def client():
    from conftest import _override_get_db
    from src.database import get_db
    app = FastAPI()
    app.include_router(whatsapp.router)
    app.dependency_overrides[get_db] = _override_get_db
    return TestClient(app)


def _search(client, q, near=None):
    params = {"q": q}
    if near:
        params.update(lat=near[0], lon=near[1])
    r = client.get("/api/v1/whatsapp/geocode", params=params, headers={"x-taxi-internal-key": "x"})
    assert r.status_code == 200
    return r.json()["results"]


def test_named_place_comes_from_places_with_colonia_and_city(client, google):
    calls, data = google
    data["places"] = [_place("Hospital General de Celaya", 20.53, -100.81,
                             ["hospital", "point_of_interest", "establishment"], "Col. Centro")]
    res = _search(client, "Hospital General")
    assert res[0]["name"] == "Hospital General de Celaya"
    assert res[0]["colonia"] == "Col. Centro" and res[0]["ciudad"] == "Celaya"
    assert res[0]["aproximado"] is False
    assert calls["geocode"] == []          # Places bastó


def test_city_level_result_is_never_used(client, google):
    # Google no encontró el hospital y devolvió "Celaya" (el centro): el taxi iría al centro
    _, data = google
    data["places"] = [_place("Celaya", *CELAYA, ["locality", "political"], ciudad="Celaya")]
    data["geocode"] = [{"formatted_address": "Celaya, Gto., México",
                        "geometry": {"location": {"lat": CELAYA[0], "lng": CELAYA[1]}, "location_type": "APPROXIMATE"},
                        "types": ["locality", "political"],
                        "address_components": [{"long_name": "Celaya", "types": ["locality", "political"]}]}]
    assert _search(client, "Hospital Inventado Celaya") == []


def test_colonia_only_is_marked_approximate(client, google):
    _, data = google
    data["places"] = [_place("Las Insurgentes", 20.54, -100.80, ["neighborhood", "political"],
                             "Las Insurgentes")]
    res = _search(client, "colonia Las Insurgentes")
    assert len(res) == 1 and res[0]["aproximado"] is True


def test_exact_results_go_first(client, google):
    _, data = google
    data["places"] = [
        _place("Calle Hidalgo", 20.52, -100.81, ["route"]),
        _place("Hidalgo 45", 20.521, -100.812, ["street_address"]),
    ]
    res = _search(client, "Hidalgo 45")
    assert res[0]["name"] == "Hidalgo 45" and res[0]["aproximado"] is False
    assert res[1]["aproximado"] is True


def test_search_is_biased_near_the_passenger(client, google):
    calls, data = google
    data["places"] = [_place("Jardín Principal", 20.2135, -100.8800, ["park", "point_of_interest"],
                             "Centro", "Salvatierra")]
    res = _search(client, "Jardín Principal", near=SALVATIERRA)
    center = calls["places"][0]["locationBias"]["circle"]["center"]
    assert (center["latitude"], center["longitude"]) == SALVATIERRA
    assert res[0]["ciudad"] == "Salvatierra"


def test_far_from_everything_is_rejected(client, google):
    _, data = google
    data["places"] = [_place("Hidalgo 45", 19.43, -99.13, ["street_address"], ciudad="CDMX")]
    assert _search(client, "Hidalgo 45") == []


def test_falls_back_to_geocoding_when_places_is_not_enabled(client, google):
    calls, data = google
    data["places_status"] = 403     # Places API (New) sin habilitar
    data["geocode"] = [{"formatted_address": "Av. Juárez 120, Zona Centro, Celaya, Gto., México",
                        "geometry": {"location": {"lat": 20.522, "lng": -100.814}, "location_type": "ROOFTOP"},
                        "types": ["street_address"],
                        "address_components": [
                            {"long_name": "Zona Centro", "types": ["sublocality_level_1", "sublocality", "political"]},
                            {"long_name": "Celaya", "types": ["locality", "political"]}]}]
    res = _search(client, "Av Juárez 120")
    assert res[0]["colonia"] == "Zona Centro" and res[0]["aproximado"] is False
    assert len(calls["geocode"]) == 1


def test_nominatim_last_resort_also_drops_city_level(client, google):
    _, data = google
    data["places_status"] = 403
    data["nominatim"] = [{"display_name": "Celaya, Guanajuato, México", "lat": str(CELAYA[0]),
                          "lon": str(CELAYA[1]), "addresstype": "city", "address": {"city": "Celaya"}}]
    assert _search(client, "Calle Rara Celaya") == []


def _rated(place, reviews):
    place["userRatingCount"] = reviews
    return place


def test_salvatierra_bus_station_duplicates_are_dropped(client, google):
    # Caso real (2026-11-16): Google regresó la Central 5 veces y el bot le dio 4 opciones al pasajero
    _, data = google
    poi = ["point_of_interest", "establishment"]
    data["places"] = [
        _rated(_place("Central de Autobuses de Salvatierra", 20.2189, -100.8801, poi, "Zona Centro", "Salvatierra"), 1231),
        _rated(_place("Salvatierra Autobuses", 20.21895, -100.88013, ["bus_station"] + poi, "Zona Centro", "Salvatierra"), 28),
        _place("Central de Autobuses Salvt Ocampo 1200", 20.21910, -100.88029, poi, "Zona Centro", "Salvatierra"),
        _place("Central de autobuses", 20.2135, -100.8804, ["parking_lot"] + poi, "Zona Centro", "Salvatierra"),
        _place("Central de autobuses Salvatierra", 20.2011, -100.9071, ["travel_agency"] + poi, "", "El Marquesado"),
    ]
    res = _search(client, "Central autobuses Salvatierra", near=SALVATIERRA)
    assert [r["name"] for r in res] == ["Central de Autobuses de Salvatierra"]


def test_places_without_reviews_stay_when_none_is_well_known(client, google):
    _, data = google
    poi = ["point_of_interest", "establishment"]
    data["places"] = [_place("Tienda Doña Mary", 20.2189, -100.8801, poi, "Centro", "Salvatierra"),
                      _place("Tienda Doña Mary 2", 20.2250, -100.8700, poi, "San Juan", "Salvatierra")]
    assert len(_search(client, "Tienda Doña Mary", near=SALVATIERRA)) == 2


def test_addresses_are_never_dropped_for_having_no_reviews(client, google):
    _, data = google
    data["places"] = [
        _rated(_place("Hidalgo Plaza", 20.2189, -100.8801, ["point_of_interest", "establishment"], "Centro", "Salvatierra"), 300),
        _place("Hidalgo 23", 20.2250, -100.8700, ["street_address"], "San Juan", "Salvatierra"),
    ]
    names = [r["name"] for r in _search(client, "Hidalgo", near=SALVATIERRA)]
    assert "Hidalgo 23" in names


def test_street_typed_without_accent_is_found(client, google):
    # Caso real (2026-11-16): Google encontró "Av Tecnológico 145" y el filtro lo tiraba por el acento
    _, data = google
    data["places"] = [_place("Av Tecnológico 145", 20.5410, -100.8160, ["street_address"], "10 de Abril")]
    res = _search(client, "Av. Tecnologico 145 Celaya")
    assert [r["name"] for r in res] == ["Av Tecnológico 145"]


# ── Viajes foráneos (2026-12-15) ──────────────────────────────────────────────
MORELIA = (19.7008, -101.1844)


def _with_state(place, state):
    place["addressComponents"].append({"longText": state, "types": ["administrative_area_level_1", "political"]})
    return place


def test_foraneo_accepted_when_customer_names_the_city(client, google):
    # Caso real 2026-12-14: "Ahí en la plaza América Morelia" → el bot no lo encontraba (filtro de ~50 km)
    _, data = google
    data["places"] = [_with_state(_place("Plaza Las Américas", *MORELIA, ["shopping_mall", "point_of_interest"],
                                         "Ventura Puente", "Morelia"), "Michoacán")]
    res = _search(client, "plaza América Morelia", near=CELAYA)
    assert res[0]["name"] == "Plaza Las Américas" and res[0]["foraneo"] is True


def test_foraneo_by_state_name(client, google):
    _, data = google
    data["places"] = [_with_state(_place("Aeropuerto Intercontinental de Querétaro", 20.6173, -100.1857,
                                         ["airport", "point_of_interest"], "", "Colón"), "Querétaro")]
    res = _search(client, "aeropuerto de Querétaro")
    assert res and res[0]["foraneo"] is True


def test_far_place_without_naming_the_city_is_rejected(client, google):
    _, data = google
    data["places"] = [_with_state(_place("Plaza Las Américas", *MORELIA, ["shopping_mall"], "", "Morelia"),
                                  "Michoacán")]
    assert _search(client, "plaza Las Américas", near=CELAYA) == []


def test_street_named_like_a_state_is_not_foraneo(client, google):
    # "Hidalgo 45" no es el estado de Hidalgo: la palabra es la calle
    _, data = google
    data["places"] = [_with_state(_place("Hidalgo 45", 20.1011, -98.7591, ["street_address"], "Centro", "Pachuca"),
                                  "Hidalgo")]
    assert _search(client, "Hidalgo 45", near=CELAYA) == []


def test_foraneo_limit_300_km(client, google):
    _, data = google
    data["places"] = [_with_state(_place("Macroplaza", 25.6694, -100.3097, ["park"], "Centro", "Monterrey"),
                                  "Nuevo León")]
    assert _search(client, "Macroplaza Monterrey") == []


def test_local_result_is_not_foraneo(client, google):
    _, data = google
    data["places"] = [_place("Hospital General de Celaya", 20.53, -100.81, ["hospital", "point_of_interest"])]
    assert _search(client, "Hospital General")[0]["foraneo"] is False


def test_estimate_warns_on_foraneo(client, google):
    body = {"origin": {"lat": CELAYA[0], "lng": CELAYA[1]}, "destination": {"lat": MORELIA[0], "lng": MORELIA[1]}}
    r = client.post("/api/v1/whatsapp/rides/estimate", json=body, headers={"x-taxi-internal-key": "x"}).json()
    assert r["foraneo"] is True and "casetas" in r["aviso"]
    body["destination"] = {"lat": 20.53, "lng": -100.81}
    r = client.post("/api/v1/whatsapp/rides/estimate", json=body, headers={"x-taxi-internal-key": "x"}).json()
    assert "aviso" not in r


def test_calle_named_like_a_state_is_not_foraneo(client, google):
    _, data = google
    data["places"] = [_with_state(_place("Calle Hidalgo", 20.1011, -98.7591, ["route"], "Centro", "Pachuca"),
                                  "Hidalgo")]
    assert _search(client, "calle Hidalgo", near=CELAYA) == []


def test_queretaro_inside_zone_is_foraneo(client, google):
    # 2026-12-16: umbral de foráneo a 25 km — Querétaro (~45 km) lleva aviso de casetas
    _, data = google
    data["places"] = [_with_state(_place("Plaza de Armas", 20.5931, -100.3897, ["park", "point_of_interest"],
                                         "Centro", "Querétaro"), "Querétaro")]
    res = _search(client, "Plaza de Armas Querétaro")
    assert res and res[0]["foraneo"] is True


def test_estimate_warns_on_salvatierra(client, google):
    body = {"origin": {"lat": CELAYA[0], "lng": CELAYA[1]}, "destination": {"lat": 20.2136, "lng": -100.8803}}
    r = client.post("/api/v1/whatsapp/rides/estimate", json=body, headers={"x-taxi-internal-key": "x"}).json()
    assert r["foraneo"] is True and "casetas" in r["aviso"]


class _FakeDB:
    def __init__(self, pois):
        self.pois = pois

    def query(self, *a):
        return self

    def filter(self, *a):
        return self

    def all(self):
        return self.pois


def test_central_de_otra_ciudad_no_cae_en_la_central_local():
    # En producción "Central de Autobuses Morelia" salía como la Central de Celaya (lista local)
    from types import SimpleNamespace
    central = SimpleNamespace(name="Central de Autobuses de Celaya", address="", lat=20.5395, lng=-100.8370,
                              kind="central", is_active=True)
    db = _FakeDB([central])
    assert whatsapp._local_poi_results(db, "Central de Autobuses Morelia", *CELAYA) == []
    assert whatsapp._local_poi_results(db, "central de autobuses de León", *CELAYA) == []
    assert whatsapp._local_poi_results(db, "Central de Autobuses", *CELAYA)[0]["name"] == central.name
    assert whatsapp._local_poi_results(db, "Central de Autobuses de Celaya", *CELAYA)[0]["name"] == central.name
