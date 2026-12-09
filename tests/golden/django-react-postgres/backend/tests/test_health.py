from tests.client import JsonClient


def test_healthz(client: JsonClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Request-ID"]


def test_readyz(client: JsonClient) -> None:
    r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["database"] == "up"


def test_unknown_route_is_404(client: JsonClient) -> None:
    r = client.get("/does-not-exist")
    assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_metrics_count_requests_by_route(client: JsonClient) -> None:
    client.get("/healthz")
    client.get("/does-not-exist")
    body = client.get("/metrics").text
    assert 'http_requests_total{method="GET",route="/healthz",status="200"}' in body
    assert 'route="unmatched",status="404"' in body
    assert "http_request_duration_seconds_bucket" in body
    assert 'route="/metrics"' not in body  # scrapes are not counted


def test_openapi_document_lists_designed_routes_only(client: JsonClient) -> None:
    spec = client.get("/openapi.json").json()
    assert "/healthz" in spec["paths"] and "/openapi.json" not in spec["paths"]
    assert spec["paths"]["/healthz"]["get"]["operationId"] == "get_healthz"
