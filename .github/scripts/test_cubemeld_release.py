#!/usr/bin/env python3
"""Offline checks for cubemeld_release.py: input loading, description assembly, age rating, screenshots."""

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("KEY", "unused")
os.environ.setdefault("KEY_ID", "unused")
os.environ.setdefault("ISSUER_ID", "unused")
sys.path.insert(0, os.path.dirname(__file__))
import cubemeld_release as rel  # noqa: E402

TEXT = {"name": "Cubemeld", "subtitle": "Magnet cube arcade games", "short": "x", "promo": "Pull in metal.",
        "keywords": "magnet,cube", "whatsNew": "New.", "description": ["One.", "{STORE_LINE}"],
        "storeLine": {"ios": "Game Center.", "android": "Google."}}


def build_root(tmp):
    root = Path(tmp)
    (root / "fastlane/store_text").mkdir(parents=True)
    (root / "fastlane/screenshots/en-US").mkdir(parents=True)
    release = {"localeMap": {"en-US": "en-US", "en-GB": "en-GB", "ar": "ar-SA"}, "storeTextDir": "store_text",
               "screenshotsManifest": "screenshots.json"}
    (root / "fastlane/release.json").write_text(json.dumps(release))
    for loc in ("en-US", "en-GB", "ar"):
        (root / f"fastlane/store_text/{loc}.json").write_text(json.dumps(TEXT))
    files = {}
    for name in ("iphone-6.9-01.jpg", "iphone-6.9-02.jpg", "ipad-13-01.jpg"):
        data = name.encode()
        (root / f"fastlane/screenshots/en-US/{name}").write_bytes(data)
        files[f"screenshots/en-US/{name}"] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    manifest = {"displayTypes": {"iphone-6.9": "APP_IPHONE_67", "ipad-13": "APP_IPAD_PRO_3GEN_129"},
                "reuse": {"en-GB": "en-US"}, "files": files}
    (root / "fastlane/screenshots.json").write_text(json.dumps(manifest))
    return root


def main():
    assert rel.description_for(TEXT) == "One.\n\nGame Center."
    assert rel.description_for(TEXT, "android") == "One.\n\nGoogle."

    with tempfile.TemporaryDirectory() as tmp:
        root = build_root(tmp)
        _, texts, shots = rel.load_inputs(root)
        assert sorted(texts) == ["ar-SA", "en-GB", "en-US"], texts
        assert [n for n, _ in shots[("en-US", "APP_IPHONE_67")]] == ["iphone-6.9-01.jpg", "iphone-6.9-02.jpg"]
        assert shots[("en-GB", "APP_IPAD_PRO_3GEN_129")] == shots[("en-US", "APP_IPAD_PRO_3GEN_129")]
        # A tampered screenshot is refused.
        (root / "fastlane/screenshots/en-US/ipad-13-01.jpg").write_bytes(b"changed")
        try:
            rel.load_inputs(root)
        except RuntimeError as exc:
            assert "SHA-256" in str(exc)
        else:
            raise AssertionError("tampered screenshot accepted")
        # Over-long text is refused.
        (root / "fastlane/screenshots/en-US/ipad-13-01.jpg").write_bytes(b"ipad-13-01.jpg")
        (root / "fastlane/store_text/ar.json").write_text(json.dumps({**TEXT, "subtitle": "x" * 31}))
        try:
            rel.load_inputs(root)
        except RuntimeError as exc:
            assert "subtitle" in str(exc)
        else:
            raise AssertionError("long subtitle accepted")

    patch = rel.age_rating_patch({"violenceCartoonOrFantasy": "INFREQUENT_OR_MILD", "contests": "NONE",
                                  "gambling": None, "lootBox": False, "kidsAgeBand": "FIVE_AND_UNDER",
                                  "unrestrictedWebAccess": True, "somethingNew": "X"})
    assert patch == {"violenceCartoonOrFantasy": "NONE", "gambling": False, "unrestrictedWebAccess": False}, patch

    a, b = b"a", b"b"
    md5 = lambda d: hashlib.md5(d).hexdigest()  # noqa: E731
    assert not rel.screenshot_plan([("1", md5(a)), ("2", md5(b))], [("x", a), ("y", b)])
    assert rel.screenshot_plan([("1", md5(b)), ("2", md5(a))], [("x", a), ("y", b)])
    assert rel.screenshot_plan([], [("x", a)])
    # A never-priced app: the schedule 404s on manualPrices and availability has no territories yet.
    class FakeClient:
        def call(self, method, path, body=None, params=None, allow_404=False):
            if path.endswith("/appPriceSchedule"):
                return {"data": {"id": "app"}}
            if path.endswith("/manualPrices"):
                assert allow_404
                return None
            if path.endswith("/appAvailabilityV2"):
                return {"data": {"id": "app", "attributes": {}}}
            raise AssertionError(path)

        def list_all(self, path, params=None):
            if path.endswith("/appPricePoints"):
                return [{"id": "p1", "attributes": {"customerPrice": "0.99"}},
                        {"id": "p0", "attributes": {"customerPrice": "0.0"}}]
            if path.endswith("/territoryAvailabilities"):
                raise rel.base.ApiError("GET", path, 404, "missing")
            if path == "/v1/territories":
                return [{"id": "USA"}, {"id": "TUR"}]
            raise AssertionError(path)

    rel.REPORT["actions"].clear()
    rel.ensure_free_price(FakeClient(), "app")
    rel.ensure_availability(FakeClient(), "app")
    assert rel.REPORT["actions"] == ["would: set the app price to free",
                                     "would: made the app available in 2 of 2 territories"], rel.REPORT["actions"]
    # An existing availability: CHN is switched off, nothing else changes.
    class Existing(FakeClient):
        def list_all(self, path, params=None):
            if path.endswith("/territoryAvailabilities"):
                return [{"id": "ta1", "attributes": {"available": True}, "relationships": {"territory": {"data": {"id": "USA"}}}},
                        {"id": "ta2", "attributes": {"available": True}, "relationships": {"territory": {"data": {"id": "CHN"}}}}]
            return super().list_all(path, params)
    rel.REPORT["actions"].clear(); rel.REPORT["warnings"].clear()
    rel.ensure_availability(Existing(), "app", ("CHN",))
    assert rel.REPORT["actions"] == ["would: removed the app from CHN"], rel.REPORT["actions"]
    assert rel.REPORT["availability"]["available"] == 1 and not rel.REPORT["warnings"], rel.REPORT
    print("cubemeld_release offline checks passed")


if __name__ == "__main__":
    main()
