#!/usr/bin/env python3
"""Upload Cubemeld's store visuals: default screenshots and app previews, custom product pages and
one product page test.

The store-media branch of the Cubemeld repository, at an exact commit, is the source of truth:

  media.json                                 checksums, page and test definitions
  sets/<A|B|C>/<locale>/<iphone|ipad>/NN.jpg screenshots of each creative set
  previews/<locale>/<iphone|ipad>.mp4        app previews

OPERATION=audit    only reads and reports what the others would change (default).
OPERATION=default  fills screenshots and previews of the editable iOS version.
OPERATION=pages    creates or refreshes the custom product pages (drafts only).
OPERATION=test     creates the product page test and its treatments (draft only).

Nothing here submits anything to App Review. Pages and tests need the app to be live first.
"""

import hashlib
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import cubemeld_iap as base  # noqa: E402
import cubemeld_release as rel  # noqa: E402

OPERATION = os.environ.get("OPERATION", "audit")
ROOT = Path(os.environ.get("CUBEMELD_MEDIA_ROOT", "media"))
WRITE = OPERATION in ("default", "pages", "test")
SHOT_TYPES = {"iphone": "APP_IPHONE_67", "ipad": "APP_IPAD_PRO_3GEN_129"}
PREVIEW_TYPES = {"iphone": "IPHONE_67", "ipad": "IPAD_PRO_3GEN_129"}
REPORT = {"operation": OPERATION, "actions": [], "warnings": []}
PENDING = []  # (resource, id, label)


class Client(base.Client):
    """Apple's tokens last 20 minutes and a full upload takes longer, so renew every 10."""

    def __init__(self):
        super().__init__()
        self.minted = time.monotonic()

    def call(self, *args, **kwargs):
        if time.monotonic() - self.minted > 600:
            self.token, self.minted = base.mint_token(), time.monotonic()
        return super().call(*args, **kwargs)


def act(message):
    REPORT["actions"].append(("" if WRITE else "would: ") + message)


def load_media(root=ROOT):
    media = json.loads((root / "media.json").read_text())
    files = {}
    for name, digest in media["files"].items():
        path = (root / name).resolve()
        path.relative_to(root.resolve())
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError(f"{name}: SHA-256 does not match media.json")
        files[name] = data
    names = {media["default"]} | {p["set"] for p in media["pages"]} | {t["set"] for t in media["test"]["treatments"]}
    for asc, locale in media["locales"].items():
        for name in names:
            for device in SHOT_TYPES:
                if not shots_for(files, name, locale, device):
                    raise RuntimeError(f"set {name} has no {device} screenshots for {asc}")
    return media, files


def shots_for(files, name, locale, device, order=None):
    prefix = f"sets/{name}/{locale}/{device}/"
    found = [(n[len(prefix):], d) for n, d in sorted(files.items()) if n.startswith(prefix)]
    if order:
        by_number = {n.split(".")[0]: (n, d) for n, d in found}
        found = [by_number[k] for k in order]
    return found


def fill(client, kind, relation, relation_type, parent_id, wanted, label):
    """Make one screenshot or preview set hold exactly `wanted` [(type, [(name, bytes)])]."""
    shots = kind == "appScreenshot"
    type_key = "screenshotDisplayType" if shots else "previewType"
    child = kind + "s"
    sets = client.list_all(f"/v1/{relation_type}/{parent_id}/{kind}Sets")
    for set_type, files in wanted:
        found = [s for s in sets if s["attributes"][type_key] == set_type]
        have = client.list_all(f"/v1/{kind}Sets/{found[0]['id']}/{child}") if found else []
        if [h["attributes"].get("sourceFileChecksum") for h in have] == [hashlib.md5(d).hexdigest() for _, d in files]:
            continue
        act(f"{label} {set_type}: {len(have)} -> {len(files)} {child}")
        if not WRITE:
            continue
        set_id = found[0]["id"] if found else client.call("POST", f"/v1/{kind}Sets", body={"data": {
            "type": f"{kind}Sets", "attributes": {type_key: set_type},
            "relationships": {relation: {"data": {"type": relation_type, "id": parent_id}}}}})["data"]["id"]
        for item in have:
            client.call("DELETE", f"/v1/{child}/{item['id']}")
        order = []
        for name, data in files:
            attributes = {"fileName": name, "fileSize": len(data)}
            if not shots:
                attributes["mimeType"] = "video/mp4"
            reserved = client.call("POST", f"/v1/{child}", body={"data": {
                "type": child, "attributes": attributes,
                "relationships": {f"{kind}Set": {"data": {"type": f"{kind}Sets", "id": set_id}}}}})["data"]
            for operation in base.ordered_upload_operations(reserved["attributes"]["uploadOperations"], len(data)):
                client.upload(operation, data)
            client.call("PATCH", f"/v1/{child}/{reserved['id']}", body={"data": {
                "type": child, "id": reserved["id"],
                "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()}}})
            order.append(reserved["id"])
            PENDING.append((child, reserved["id"], f"{label}/{name}"))
        client.call("PATCH", f"/v1/{kind}Sets/{set_id}/relationships/{child}",
                    body={"data": [{"type": child, "id": i} for i in order]})


def fill_localization(client, media, files, relation, relation_type, loc_id, asc, name, order=None, label=""):
    locale = media["locales"][asc]
    fill(client, "appScreenshot", relation, relation_type, loc_id,
         [(t, shots_for(files, name, locale, d, order)) for d, t in SHOT_TYPES.items()], f"{label} {asc}")
    clips = [(t, [(f"{d}.mp4", files[f"previews/{locale}/{d}.mp4"])]) for d, t in PREVIEW_TYPES.items()
             if f"previews/{locale}/{d}.mp4" in files]
    if clips:
        fill(client, "appPreview", relation, relation_type, loc_id, clips, f"{label} {asc}")


def default_page(client, app_id, media, files):
    versions = client.list_all(f"/v1/apps/{app_id}/appStoreVersions", params={"filter[platform]": "IOS", "limit": 50})
    REPORT["versions"] = [{"version": v["attributes"]["versionString"], "state": rel.version_state(v)} for v in versions]
    editable = [v for v in versions if rel.version_state(v) in rel.EDITABLE]
    if not editable:
        message = "no editable iOS version; the default page changes with the next version"
        if OPERATION == "default":
            raise RuntimeError(message)
        REPORT["warnings"].append(message)
        return
    for loc in client.list_all(f"/v1/appStoreVersions/{editable[0]['id']}/appStoreVersionLocalizations",
                               params={"limit": 50}):
        asc = loc["attributes"]["locale"]
        if asc in media["locales"]:
            fill_localization(client, media, files, "appStoreVersionLocalization", "appStoreVersionLocalizations",
                              loc["id"], asc, media["default"], label="default")


def custom_pages(client, app_id, media, files):
    pages = {p["attributes"]["name"]: p for p in client.list_all(f"/v1/apps/{app_id}/appCustomProductPages",
                                                                params={"limit": 200})}
    for spec in media["pages"]:
        page = pages.get(spec["name"])
        if page is None:
            act(f"create custom page {spec['name']}")
            if not WRITE:
                continue
            locs = [{"type": "appCustomProductPageLocalizations", "id": "${loc-" + asc + "}",
                     "attributes": {"locale": asc}} for asc in media["locales"]]
            page = client.call("POST", "/v1/appCustomProductPages", body={
                "data": {"type": "appCustomProductPages", "attributes": {"name": spec["name"]}, "relationships": {
                    "app": {"data": {"type": "apps", "id": app_id}},
                    "appCustomProductPageVersions": {"data": [
                        {"type": "appCustomProductPageVersions", "id": "${version}"}]}}},
                "included": [{"type": "appCustomProductPageVersions", "id": "${version}", "relationships": {
                    "appCustomProductPageLocalizations": {"data": [
                        {"type": loc["type"], "id": loc["id"]} for loc in locs]}}}, *locs]})["data"]
        versions = client.list_all(f"/v1/appCustomProductPages/{page['id']}/appCustomProductPageVersions")
        draft = [v for v in versions if v["attributes"].get("state") in ("PREPARE_FOR_SUBMISSION", "REJECTED")]
        if not draft:
            REPORT["warnings"].append(f"custom page {spec['name']} has no draft; left as is")
            continue
        REPORT.setdefault("pages", {})[spec["name"]] = page["attributes"].get("url")
        locs = [loc for loc in client.list_all(
            f"/v1/appCustomProductPageVersions/{draft[0]['id']}/appCustomProductPageLocalizations")
            if loc["attributes"]["locale"] in media["locales"]]

        def fill_one(loc, spec=spec):
            fill_localization(client, media, files, "appCustomProductPageLocalization",
                              "appCustomProductPageLocalizations", loc["id"], loc["attributes"]["locale"],
                              spec["set"], spec.get("order"), spec["name"])

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(fill_one, locs))


def page_test(client, app_id, media, files):
    spec = media["test"]
    tests = [t for t in client.list_all(f"/v1/apps/{app_id}/appStoreVersionExperimentsV2", params={"limit": 200})
             if t["attributes"]["name"] == spec["name"]]
    if not tests:
        act(f"create test {spec['name']} with {len(spec['treatments'])} treatments")
        if not WRITE:
            return
        tests = [client.call("POST", "/v2/appStoreVersionExperiments", body={"data": {
            "type": "appStoreVersionExperiments",
            "attributes": {"name": spec["name"], "platform": "IOS", "trafficProportion": spec["trafficProportion"]},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}})["data"]]
    test = tests[0]
    if test["attributes"].get("state") not in (None, "PREPARE_FOR_SUBMISSION", "REJECTED"):
        REPORT["warnings"].append(f"test is {test['attributes']['state']}; left as is")
        return
    have = {t["attributes"]["name"]: t for t in client.list_all(
        f"/v2/appStoreVersionExperiments/{test['id']}/appStoreVersionExperimentTreatments")}
    for treatment in spec["treatments"]:
        item = have.get(treatment["name"])
        if item is None:
            act(f"create treatment {treatment['name']}")
            if not WRITE:
                continue
            item = client.call("POST", "/v1/appStoreVersionExperimentTreatments", body={"data": {
                "type": "appStoreVersionExperimentTreatments", "attributes": {"name": treatment["name"]},
                "relationships": {"appStoreVersionExperimentV2": {"data": {
                    "type": "appStoreVersionExperiments", "id": test["id"]}}}}})["data"]
        path = f"/v1/appStoreVersionExperimentTreatments/{item['id']}/appStoreVersionExperimentTreatmentLocalizations"
        locs = {loc["attributes"]["locale"]: loc for loc in client.list_all(path)}
        for asc in media["locales"]:
            loc = locs.get(asc)
            if loc is None:
                act(f"add {asc} to treatment {treatment['name']}")
                if not WRITE:
                    continue
                loc = client.call("POST", "/v1/appStoreVersionExperimentTreatmentLocalizations", body={"data": {
                    "type": "appStoreVersionExperimentTreatmentLocalizations", "attributes": {"locale": asc},
                    "relationships": {"appStoreVersionExperimentTreatment": {"data": {
                        "type": "appStoreVersionExperimentTreatments", "id": item["id"]}}}}})["data"]
            fill_localization(client, media, files, "appStoreVersionExperimentTreatmentLocalization",
                              "appStoreVersionExperimentTreatmentLocalizations", loc["id"], asc, treatment["set"],
                              label=treatment["name"])


def wait_for_processing(client, seconds=900):
    """Screenshots finish in minutes. Apple may take up to a day for previews, so those only warn."""
    deadline = time.time() + seconds
    pending = [p for p in PENDING if p[0] == "appScreenshots"]
    while pending and time.time() < deadline:
        for item in list(pending):
            state = (client.call("GET", f"/v1/{item[0]}/{item[1]}")["data"]["attributes"]
                     .get("assetDeliveryState") or {}).get("state")
            if state in ("COMPLETE", "FAILED"):
                pending.remove(item)
                if state == "FAILED":
                    REPORT["warnings"].append(f"{item[2]} failed processing")
        if pending:
            time.sleep(10)
    REPORT["warnings"] += [f"{p[2]} still processing" for p in pending]
    REPORT["uploaded"] = len(PENDING)


def main():
    if OPERATION not in ("audit", "default", "pages", "test"):
        raise RuntimeError("OPERATION must be audit, default, pages or test")
    media, files = load_media()
    client = Client()
    app_id = rel.find_app(client)["id"]
    if OPERATION in ("audit", "default"):
        default_page(client, app_id, media, files)
    if OPERATION in ("audit", "pages"):
        custom_pages(client, app_id, media, files)
    if OPERATION in ("audit", "test"):
        page_test(client, app_id, media, files)
    wait_for_processing(client)


if __name__ == "__main__":
    try:
        main()
        REPORT["result"] = "ok"
    except Exception as exc:  # noqa: BLE001 - the report must always be written
        REPORT["result"] = "error"
        REPORT["error"] = f"{type(exc).__name__}: {exc}"[:2000]
    print(json.dumps(REPORT, indent=1, ensure_ascii=False))
    sys.exit(0 if REPORT["result"] == "ok" else 1)
