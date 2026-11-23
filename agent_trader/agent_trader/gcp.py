"""Minimal Google Cloud access with the VM service account (stdlib only, no google-cloud libs).

Token: metadata server. Secret Manager: versions/latest:access. GCS: JSON API (list, get, copy,
delete). Everything raises GcpError on failure so callers can fail closed.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request

METADATA = "http://metadata.google.internal/computeMetadata/v1"
GCS = "https://storage.googleapis.com/storage/v1"


class GcpError(Exception):
    pass


class _Token:
    value: str = ""
    expires: float = 0.0


_TOKEN = _Token()


def token() -> str:
    if _TOKEN.value and time.time() < _TOKEN.expires - 60:
        return _TOKEN.value
    req = urllib.request.Request(f"{METADATA}/instance/service-accounts/default/token",
                                 headers={"Metadata-Flavor": "Google"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        raise GcpError(f"metadata token: {e}") from e
    _TOKEN.value, _TOKEN.expires = d["access_token"], time.time() + int(d.get("expires_in", 300))
    return _TOKEN.value


def request(method: str, url: str, body: bytes | None = None, raw: bool = False, timeout: int = 30):
    hdrs = {"Authorization": f"Bearer {token()}"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        detail = e.read()[:300].decode(errors="replace")
        raise GcpError(f"{method} {url.split('?')[0]}: HTTP {e.code} {detail}") from e
    except Exception as e:  # noqa: BLE001
        raise GcpError(f"{method} {url.split('?')[0]}: {e}") from e
    if raw:
        return data
    return json.loads(data) if data else {}


def access_secret(project: str, name: str) -> str:
    url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access"
    d = request("GET", url)
    return base64.b64decode(d["payload"]["data"]).decode().strip()


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


class GcsBucket:
    """The few object operations the watchlist intake needs."""

    def __init__(self, bucket: str):
        self.bucket = bucket

    def list(self, prefix: str) -> list[dict]:
        out, page = [], None
        while True:
            qs = {"prefix": prefix, "fields": "items(name,size,updated,generation),nextPageToken"}
            if page:
                qs["pageToken"] = page
            d = request("GET", f"{GCS}/b/{_q(self.bucket)}/o?{urllib.parse.urlencode(qs)}")
            out += d.get("items", [])
            page = d.get("nextPageToken")
            if not page:
                return out

    def read(self, name: str) -> bytes:
        return request("GET", f"{GCS}/b/{_q(self.bucket)}/o/{_q(name)}?alt=media", raw=True)

    def write(self, name: str, data: bytes, content_type: str = "text/plain") -> None:
        url = (f"https://storage.googleapis.com/upload/storage/v1/b/{_q(self.bucket)}/o?"
               f"uploadType=media&name={_q(name)}")
        req_hdr_body = data
        hdrs = {"Authorization": f"Bearer {token()}", "Content-Type": content_type}
        req = urllib.request.Request(url, data=req_hdr_body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30):
                pass
        except Exception as e:  # noqa: BLE001
            raise GcpError(f"upload {name}: {e}") from e

    def move(self, src: str, dst: str) -> None:
        request("POST", f"{GCS}/b/{_q(self.bucket)}/o/{_q(src)}/rewriteTo/b/{_q(self.bucket)}/o/{_q(dst)}", b"{}")
        request("DELETE", f"{GCS}/b/{_q(self.bucket)}/o/{_q(src)}", raw=True)
