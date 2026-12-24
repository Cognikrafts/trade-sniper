"""Google Cloud access for the VM. Does nothing unless GCP_PROJECT is set.

Uses the VM's own service account, so no key files are needed.
"""
import base64
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import settings

METADATA = ("http://metadata.google.internal/computeMetadata/v1/instance/"
            "service-accounts/default/token")
STORAGE = "https://storage.googleapis.com"


def enabled():
    return bool(os.environ.get("GCP_PROJECT"))


def _open(url, body=None, headers=None):
    req = urllib.request.Request(METADATA, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=10) as r:
        token = json.loads(r.read())["access_token"]
    req = urllib.request.Request(url, body, {**(headers or {}), "Authorization": f"Bearer {token}"})
    return urllib.request.urlopen(req, timeout=60)


def secret(name, env):
    """From Secret Manager on the VM, or from an environment variable elsewhere."""
    if not enabled():
        return os.environ.get(env, "").strip()
    project = os.environ["GCP_PROJECT"]
    with _open(f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}"
               "/versions/latest:access") as r:
        return base64.b64decode(json.loads(r.read())["payload"]["data"]).decode().strip()


def upload(path, name):
    if enabled():
        query = urllib.parse.urlencode({"uploadType": "media", "name": name})
        with _open(f"{STORAGE}/upload/storage/v1/b/{os.environ['GCS_BUCKET']}/o?{query}",
                   path.read_bytes(), {"Content-Type": "application/octet-stream"}):
            pass


def download(name, path, bucket=None):
    """True if the file was in the bucket. Other failures raise."""
    if not enabled():
        return False
    try:
        with _open(f"{STORAGE}/storage/v1/b/{bucket or os.environ['GCS_BUCKET']}/o/"
                   f"{urllib.parse.quote(name, safe='')}?alt=media") as r:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            with open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise
    settings.replace(tmp, path)
    return True


def list_files(prefix="", bucket=None):
    """[(name, size)] of everything under the prefix."""
    out, page = [], ""
    while True:
        query = urllib.parse.urlencode({"prefix": prefix, "pageToken": page,
                                        "fields": "nextPageToken,items(name,size)"})
        with _open(f"{STORAGE}/storage/v1/b/{bucket or os.environ['GCS_BUCKET']}/o?{query}") as r:
            reply = json.loads(r.read())
        out += [(x["name"], int(x["size"])) for x in reply.get("items", [])]
        page = reply.get("nextPageToken")
        if not page:
            return out


def sync(prefix, folder, wanted, bucket=None):
    """Copy wanted files that are missing here or have changed size. Returns how many."""
    todo = []
    for name, size in list_files(prefix, bucket):
        relative = name[len(prefix):].lstrip("/")
        if not relative or name.endswith("/") or ".." in relative.split("/") or not wanted(relative):
            continue
        path = folder / relative
        if not path.exists() or path.stat().st_size != size:
            todo.append((name, path))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda x: download(*x, bucket), todo))
    return len(todo)
