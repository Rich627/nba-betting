"""Mocked HTTP for the Kalshi tests: no network, records every request."""
import json as _json


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.content = b"" if body is None else _json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeSession:
    """routes: {(METHOD, path-suffix): body | (status, body) | callable(params, json) -> ...}"""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "params": params, "json": json, "headers": headers})
        for (m, suffix), resp in self.routes.items():
            if m == method and url.split("?")[0].endswith(suffix):
                if callable(resp):
                    resp = resp(params, json)
                if isinstance(resp, tuple):
                    return FakeResponse(*resp)
                return FakeResponse(200, resp)
        return FakeResponse(404, {"error": {"code": "not_found", "message": url}})

    def posts(self):
        return [c for c in self.calls if c["method"] in ("POST", "DELETE", "PUT")]


def market(ticker, ask="0.5000", status="active", **kw):
    return {"market": {"ticker": ticker, "status": status, "yes_ask_dollars": ask,
                       "event_ticker": ticker.rsplit("-", 1)[0], **kw}}
