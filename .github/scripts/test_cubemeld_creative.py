#!/usr/bin/env python3
"""Offline checks for cubemeld_creative.py against a small fake of App Store Connect."""

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

for key in ("KEY", "KEY_ID", "ISSUER_ID"):
    os.environ.setdefault(key, "unused")
sys.path.insert(0, os.path.dirname(__file__))
import cubemeld_creative as creative  # noqa: E402


class Fake:
    """Stores what is created and answers child lists by parent."""

    def __init__(self):
        self.items, self.count, self.writes, self.lock = {}, 0, [], threading.RLock()

    def add(self, kind, attributes, parent):
        self.count += 1
        item = {"type": kind, "id": str(self.count), "attributes": dict(attributes)}
        self.items[item["id"]] = (item, parent)
        return item

    def list_all(self, path, params=None):
        with self.lock:
            return self._list_all(path)

    def _list_all(self, path):
        _, _, _, parent, child = path.split("/")
        child = {"appStoreVersionExperimentsV2": "appStoreVersionExperiments"}.get(child, child)
        return [i for i, p in self.items.values() if p == parent and i["type"] == child]

    def call(self, method, path, body=None, params=None, allow_404=False):
        with self.lock:
            return self._call(method, path, body)

    def _call(self, method, path, body):
        if method == "GET":
            item = self.items[path.split("/")[-1]][0]
            return {"data": {**item, "attributes": {**item["attributes"], "assetDeliveryState": {"state": "COMPLETE"}}}}
        self.writes.append((method, path))
        if method == "DELETE":
            self.items.pop(path.split("/")[-1])
        elif method == "PATCH" and "/relationships/" not in path:
            self.items[body["data"]["id"]][0]["attributes"].update(body["data"]["attributes"])
        elif method == "POST":
            data = body["data"]
            parents = [r["data"]["id"] for r in data["relationships"].values() if isinstance(r["data"], dict)]
            item = self.add(data["type"], {**data["attributes"], "uploadOperations": []}, parents[0])
            for extra in body.get("included", []):
                if extra["type"] == "appCustomProductPageVersions":
                    version = self.add(extra["type"], {"state": "PREPARE_FOR_SUBMISSION"}, item["id"])
                else:
                    self.add(extra["type"], extra["attributes"], version["id"])
            return {"data": item}
        return None

    def upload(self, operation, data):
        raise AssertionError("no operations were offered")


def build(root):
    files = {}
    for name in "ABC":
        for device in ("iphone", "ipad"):
            for n in ("01", "02"):
                files[f"sets/{name}/en-US/{device}/{n}.jpg"] = f"{name}{device}{n}".encode()
    files["previews/en-US/iphone.mp4"] = b"clip"
    for name, data in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    media = {"default": "A", "locales": {"en-US": "en-US", "en-GB": "en-US"},
             "pages": [{"name": "Sports", "set": "B", "order": ["02", "01"]}],
             "test": {"name": "First look", "trafficProportion": 100,
                      "treatments": [{"name": "Sports", "set": "B"}, {"name": "Family", "set": "C"}]},
             "files": {n: hashlib.sha256(d).hexdigest() for n, d in files.items()}}
    (root / "media.json").write_text(json.dumps(media))


def check_token_renewal():
    minted = []
    creative.base.mint_token = lambda: minted.append(1) or f"token{len(minted)}"
    creative.base.Client.call = lambda self, *args, **kwargs: self.token
    client = creative.Client()
    assert client.call("GET", "/x") == "token1"
    client.minted -= 601
    assert [client.call("GET", "/x"), client.call("GET", "/x")] == ["token2", "token2"]


def main():
    check_token_renewal()
    creative.base.ordered_upload_operations = lambda operations, size: []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        build(root)
        media, files = creative.load_media(root)
        assert [n for n, _ in creative.shots_for(files, "B", "en-US", "iphone", ["02", "01"])] == ["02.jpg", "01.jpg"]

        # An audit writes nothing.
        fake = Fake()
        creative.WRITE = False
        creative.custom_pages(fake, "app", media, files)
        creative.page_test(fake, "app", media, files)
        assert fake.writes == [] and len(creative.REPORT["actions"]) == 2

        # A write fills every language, and a second run changes nothing.
        creative.WRITE = True
        for run in (creative.custom_pages, creative.page_test):
            run(fake, "app", media, files)
            before = len(fake.writes)
            run(fake, "app", media, files)
            assert len(fake.writes) == before, fake.writes[before:]
        shots = [i for i, _ in fake.items.values() if i["type"] == "appScreenshots"]
        clips = [i for i, _ in fake.items.values() if i["type"] == "appPreviews"]
        assert len(shots) == 3 * 2 * 2 * 2, len(shots)  # page + 2 treatments, 2 languages, 2 devices, 2 images
        assert len(clips) == 3 * 2 and all(c["attributes"]["mimeType"] == "video/mp4" for c in clips)
        creative.wait_for_processing(fake, 1)

        # A tampered file is refused.
        (root / "previews/en-US/iphone.mp4").write_bytes(b"changed")
        try:
            creative.load_media(root)
        except RuntimeError as exc:
            assert re.search("SHA-256", str(exc))
        else:
            raise AssertionError("tampered file accepted")
    print("cubemeld creative: ok")


if __name__ == "__main__":
    main()
