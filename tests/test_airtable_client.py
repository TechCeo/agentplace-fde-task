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
