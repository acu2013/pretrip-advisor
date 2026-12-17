"""NMS-API client: OAuth2 token handling, per-airport query, tolerant parsing.
No network: requests is replaced with a fake."""
import pytest

from pretrip import notams, rules


class Resp:
    def __init__(self, status, body=None, url="https://api-staging.cgifederal-aim.com/x"):
        self.status_code, self._body, self.url = status, body, url
        self.ok = 200 <= status < 300
        self.content = b"" if body is None else b"x"

    def json(self):
        return self._body


def feature(number, text, loc="ATL", **extra):
    n = {"number": number, "location": loc, "icaoLocation": "KATL", "text": text,
         "effectiveStart": "2026-12-17T00:00:00.000Z", "effectiveEnd": "PERM"}
    n.update(extra)
    return {"type": "Feature", "properties": {"coreNOTAMData": {"notam": n}}}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("NOTAM_PROVIDER", "nms")
    monkeypatch.setenv("FAA_CLIENT_ID", "id")
    monkeypatch.setenv("FAA_CLIENT_SECRET", "secret")
    monkeypatch.delenv("NMS_BASE_URL", raising=False)
    monkeypatch.delenv("NMS_TOKEN_URL", raising=False)
    monkeypatch.setattr(notams, "NMS_MIN_INTERVAL", 0)
    notams._token.update(value=None, expires=0)
    notams._cache.clear()
    calls = {"post": [], "get": [], "get_answers": []}

    def post(url, data=None, headers=None, timeout=None):
        calls["post"].append((url, data, headers))
        return Resp(200, {"access_token": f"tok{len(calls['post'])}", "expires_in": "1799"})

    def get(url, params=None, headers=None, timeout=None):
        calls["get"].append((url, params, headers))
        answers = calls["get_answers"]
        return answers.pop(0) if answers else Resp(200, {"data": {"geojson": []}})

    monkeypatch.setattr(notams.requests, "post", post)
    monkeypatch.setattr(notams.requests, "get", get)
    return calls


def test_urls_follow_base(monkeypatch):
    monkeypatch.delenv("NMS_BASE_URL", raising=False)
    monkeypatch.delenv("NMS_TOKEN_URL", raising=False)
    assert notams.nms_base_url() == "https://api-staging.cgifederal-aim.com/nmsapi/v1"
    assert notams.nms_token_url() == "https://api-staging.cgifederal-aim.com/v1/auth/token"
    monkeypatch.setenv("NMS_BASE_URL", "https://api-nms.aim.faa.gov/nmsapi/v1/")
    assert notams.nms_token_url() == "https://api-nms.aim.faa.gov/v1/auth/token"
    monkeypatch.setenv("NMS_TOKEN_URL", "https://example.test/oauth/token")
    assert notams.nms_token_url() == "https://example.test/oauth/token"


def test_query_uses_bearer_and_geojson(fake):
    fake["get_answers"].append(Resp(200, {"data": {"geojson": [
        feature("12/001", "RWY 08L/26R CLSD"),
        feature("12/002", "TWY B CLSD", cancelationDate="2026-12-01T00:00:00.000Z")]}}))
    ns = notams.get("KATL")
    assert [n["number"] for n in ns] == ["12/001"]  # cancelled one dropped
    url, params, headers = fake["get"][0]
    assert url == "https://api-staging.cgifederal-aim.com/nmsapi/v1/notams"
    assert params == {"location": "KATL"}
    assert headers["Authorization"] == "Bearer tok1"
    assert headers["nmsResponseFormat"] == "GEOJSON"
    assert fake["post"][0][1] == {"grant_type": "client_credentials"}
    assert fake["post"][0][2]["Authorization"].startswith("Basic ")
    # Cached: no second request, token reused.
    notams.get("KATL")
    assert len(fake["get"]) == 1 and len(fake["post"]) == 1


def test_expired_token_refreshed_once(fake):
    fake["get_answers"] += [Resp(401), Resp(200, {"data": {"geojson": [feature("1", "RWY 9 CLSD")]}})]
    assert len(notams.get("KATL")) == 1
    assert len(fake["post"]) == 2
    assert fake["get"][1][2]["Authorization"] == "Bearer tok2"


def test_falls_back_to_faa_identifier(fake):
    fake["get_answers"] += [Resp(200, {"data": {"geojson": []}}),
                            Resp(200, {"data": {"geojson": [feature("1", "RWY 9 CLSD")]}})]
    assert len(notams.get("KATL")) == 1
    assert [g[1]["location"] for g in fake["get"]] == ["KATL", "ATL"]


def test_failures_are_reported(fake, monkeypatch):
    fake["get_answers"] += [Resp(500), Resp(500)]
    with pytest.raises(notams.NotamError, match="HTTP 500"):
        notams.get("KATL")
    monkeypatch.setattr(notams.requests, "post", lambda *a, **k: Resp(401))
    notams._token.update(value=None, expires=0)
    notams._cache.clear()
    with pytest.raises(notams.NotamError, match="rejected"):
        notams.get("KDFW")


def test_missing_credentials(fake, monkeypatch):
    monkeypatch.delenv("FAA_CLIENT_ID")
    with pytest.raises(notams.NotamError, match="not set"):
        notams.get("KATL")


def test_tolerant_shapes():
    f = feature("1", "x")
    assert notams.features({"data": {"geojson": [f]}}) == [f]
    assert notams.features({"type": "FeatureCollection", "features": [f]}) == [f]
    assert notams.features([f]) == [f]
    assert notams.features({"data": {}}) == []
    assert notams.normalize({"properties": {"coreNOTAMData": {"notam": {"number": "1"},
           "notamTranslation": [{"simpleText": "RWY 9 CLSD"}]}}})["text"] == "RWY 9 CLSD"


def test_runway_pairs():
    assert notams.runways("RWY 08L/26R CLSD") == {"8L", "26R"}
    assert notams.runways("RWY 09 FICON 3/3/3") == {"9"}
    assert notams.runways("ILS RWY 27C GP U/S") == {"27C"}


def test_closure_of_opposite_end_takes_out_approach():
    import yaml
    from datetime import datetime, timezone
    ncfg = yaml.safe_load(open("config.yaml"))["notams"]
    raw = [notams.normalize(feature("1", "RWY 08L/26R CLSD"))]
    t = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
    affecting, _ = rules.approach_outages({"runway": "26R"}, raw, t, t, ncfg)
    assert affecting
    affecting, _ = rules.approach_outages({"runway": "27L"}, raw, t, t, ncfg)
    assert not affecting


def test_cancel_and_intl_duplicates_dropped(fake):
    fake["get_answers"].append(Resp(200, {"status": "Success", "data": {"geojson": [
        feature("12/001", "RWY 08L/26R CLSD", classification="DOM", type="N"),
        feature("A1234/26", "RWY 08L/26R CLSD", classification="INTL", type="N"),
        feature("12/002", "NOTAMC 12/000", classification="DOM", type="C")]}}))
    assert [n["number"] for n in notams.get("KATL")] == ["12/001"]


def test_intl_kept_abroad(fake):
    fake["get_answers"].append(Resp(200, {"data": {"geojson": [
        feature("A1234/26", "RWY 06L/24R CLSD", loc="CYYZ", classification="INTL")]}}))
    assert len(notams.get("CYYZ")) == 1


def test_failure_status_reported(fake):
    fake["get_answers"].append(Resp(200, {"status": "Failure", "errors": [
        {"code": "1", "message": "Encountered unexpected query parameter format"}]}))
    with pytest.raises(notams.NotamError, match="unexpected query parameter"):
        notams.get("KATL")
