"""The real Airtable client, against a fake HTTP transport: request shape and error mapping."""

import json

import httpx
import pytest

from app.config import Settings
from app.upstream import AirtableUpstream, UpstreamRejected, UpstreamUnavailable


def client_returning(status, body=None, seen=None, exc=None):
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append(request)
        if exc:
            raise exc
        return httpx.Response(status, json=body or {})
    return httpx.Client(transport=httpx.MockTransport(handler))


def settings():
    s = Settings()
    s.airtable_token, s.airtable_base_id, s.airtable_table = "pat-test", "appTEST", "Requests"
    return s


def test_upsert_request_shape():
    seen = []
    up = AirtableUpstream(settings(), client_returning(200, {"records": [{"id": "rec123"}]}, seen))
    assert up.upsert({"Request ID": "BRS-1"}) == "rec123"
    req = seen[0]
    assert req.method == "PATCH"
    assert str(req.url) == "https://api.airtable.com/v0/appTEST/Requests"
    assert req.headers["Authorization"] == "Bearer pat-test"
    body = json.loads(req.content)
    assert body["performUpsert"] == {"fieldsToMergeOn": ["Request ID"]}


@pytest.mark.parametrize("status", [429, 500, 503])
def test_transient_statuses_are_retryable(status):
    with pytest.raises(UpstreamUnavailable):
        AirtableUpstream(settings(), client_returning(status)).upsert({"Request ID": "x"})


def test_timeout_is_retryable():
    up = AirtableUpstream(settings(), client_returning(0, exc=httpx.ReadTimeout("slow")))
    with pytest.raises(UpstreamUnavailable):
        up.upsert({"Request ID": "x"})


@pytest.mark.parametrize("status", [401, 403, 422])
def test_client_errors_are_permanent(status):
    with pytest.raises(UpstreamRejected):
        AirtableUpstream(settings(), client_returning(status)).upsert({"Request ID": "x"})


def test_find_uses_escaped_formula_and_follows_pages():
    seen = []
    pages = iter([{"records": [{"id": "rec1", "fields": {}}], "offset": "p2"},
                  {"records": [{"id": "rec2", "fields": {}}]}])

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=next(pages))

    up = AirtableUpstream(settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    assert [r["id"] for r in up.find("Email", 'a"b@example.com')] == ["rec1", "rec2"]
    assert seen[0].url.params["filterByFormula"] == '{Email}="a\\"b@example.com"'
    assert seen[1].url.params["offset"] == "p2"


def test_purge_selects_example_com_and_deletes_in_batches_of_ten():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"records": [{"id": f"rec{i}", "fields": {}} for i in range(23)]})
        ids = request.url.params.get_list("records[]")
        return httpx.Response(200, json={"records": [{"id": i, "deleted": True} for i in ids]})

    up = AirtableUpstream(settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    recs = up.find_test_records()
    assert 'RIGHT(LOWER({Email}), 12)="@example.com"' == calls[0].url.params["filterByFormula"]
    assert up.delete([r["id"] for r in recs]) == 23
    assert [len(c.url.params.get_list("records[]")) for c in calls[1:]] == [10, 10, 3]
