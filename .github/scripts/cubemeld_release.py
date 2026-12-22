#!/usr/bin/env python3
"""Prepare and submit Cubemeld's App Store version (free download with one Full game purchase).

The Cubemeld checkout at the pinned source_ref is the source of truth:

  fastlane/release.json          version, URLs, category, content rights, age rating policy, review note
  fastlane/store_text/<loc>.json name, subtitle, description, keywords, promotional text, what's new
  fastlane/screenshots.json      every screenshot with its SHA-256 (fastlane/screenshots/<loc>/...)

OPERATION=audit (default) only reads and reports what metadata/submit would change.
OPERATION=metadata fills the editable iOS version: version and app-info localizations, screenshots,
  category, content rights, age rating, review note, free price and availability when missing.
  Screenshots are replaced only in a set whose checksums differ from the manifest.
OPERATION=submit runs metadata, attaches build BUILD_NUMBER, submits the Full game purchase with
  the version and sends the version to App Review.

App Privacy answers have no API; the report reminds whoever runs this to set them in the web UI.
Secrets stay in memory; only a sanitized JSON report is printed.
"""

import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import cubemeld_iap as base  # noqa: E402  (token minting, API client, upload checks)

BUNDLE_ID = "com.wodo.gamehub"
IAP_PRODUCT_ID = "com.wodo.gamehub.fullgame"
OPERATION = os.environ.get("OPERATION", "audit")
ROOT = Path(os.environ.get("CUBEMELD_ROOT", "cubemeld"))
BUILD_NUMBER = os.environ.get("BUILD_NUMBER", "").strip()
WRITE = OPERATION in ("metadata", "submit")
EDITABLE = {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
LIVE = {"READY_FOR_SALE", "READY_FOR_DISTRIBUTION", "REPLACED_WITH_NEW_VERSION", "REMOVED_FROM_SALE"}
REPORT = {"operation": OPERATION, "actions": [], "warnings": []}

# Age rating fields: content levels become NONE, yes/no questions become False. Anything else the
# API returns (overrides, kids band, URLs) is left alone.
AGE_LEVELS = {
    "alcoholTobaccoOrDrugUseOrReferences", "contests", "gamblingSimulated", "gunsOrOtherWeapons",
    "horrorOrFearThemes", "matureOrSuggestiveThemes", "medicalOrTreatmentInformation",
    "profanityOrCrudeHumor", "sexualContentGraphicAndNudity", "sexualContentOrNudity",
    "violenceCartoonOrFantasy", "violenceRealistic", "violenceRealisticProlongedGraphicOrSadistic",
}
AGE_FLAGS = {
    "advertising", "ageAssurance", "gambling", "healthOrWellnessTopics", "lootBox", "messagingAndChat",
    "parentalControls", "unrestrictedWebAccess", "userGeneratedContent",
}
AGE_KEEP = {"kidsAgeBand", "ageRatingOverride", "ageRatingOverrideV2", "koreaAgeRatingOverride",
            "developerAgeRatingInfoUrl", "seventeenPlus", "gamblingAndContests"}


def act(message):
    REPORT["actions"].append(("" if WRITE else "would: ") + message)


def warn(message):
    REPORT["warnings"].append(message)


# ---------------------------------------------------------------- inputs (pure, tested offline)

def description_for(text, platform="ios"):
    lines = [text["storeLine"][platform] if line == "{STORE_LINE}" else line for line in text["description"]]
    return "\n\n".join(lines)


def check_text(locale, text):
    limits = {"name": 30, "subtitle": 30, "keywords": 100, "promo": 170, "whatsNew": 4000}
    for key, limit in limits.items():
        value = text.get(key, "")
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise RuntimeError(f"{locale}: {key} must be 1-{limit} characters")
    if len(description_for(text)) > 4000:
        raise RuntimeError(f"{locale}: description is over 4000 characters")


def age_rating_patch(attributes):
    patch = {}
    for key, value in attributes.items():
        if key in AGE_KEEP:
            continue
        if key in AGE_LEVELS and value != "NONE":
            patch[key] = "NONE"
        elif key in AGE_FLAGS and value is not False:
            patch[key] = False
    return patch


def load_inputs(root=ROOT):
    release = json.loads((root / "fastlane/release.json").read_text())
    texts = {}
    for store_locale, asc_locale in release["localeMap"].items():
        path = root / "fastlane" / release["storeTextDir"] / f"{store_locale}.json"
        text = json.loads(path.read_text())
        check_text(store_locale, text)
        texts[asc_locale] = text
    manifest = json.loads((root / "fastlane" / release["screenshotsManifest"]).read_text())
    shots = {}  # (asc_locale, displayType) -> [(name, bytes)]
    for rel, meta in sorted(manifest["files"].items()):
        path = (root / "fastlane" / rel).resolve()
        path.relative_to((root / "fastlane").resolve())
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != meta["sha256"]:
            raise RuntimeError(f"{rel}: SHA-256 does not match screenshots.json")
        _, store_locale, name = rel.split("/")
        device = name.rsplit("-", 1)[0]
        asc_locale = release["localeMap"][store_locale]
        shots.setdefault((asc_locale, manifest["displayTypes"][device]), []).append((name, data))
    for reuse_as, source in manifest.get("reuse", {}).items():
        for (locale, display), files in list(shots.items()):
            if locale == release["localeMap"][source]:
                shots[(release["localeMap"][reuse_as], display)] = files
    return release, texts, shots


# ---------------------------------------------------------------- App Store Connect

def find_app(client, bundle_id=BUNDLE_ID):
    apps = client.call("GET", "/v1/apps", params={"filter[bundleId]": bundle_id})["data"]
    apps = [a for a in apps if a["attributes"]["bundleId"] == bundle_id]
    if len(apps) != 1:
        raise RuntimeError(f"Expected exactly one App Store Connect app for {bundle_id}")
    return apps[0]


def version_state(version):
    attrs = version["attributes"]
    return attrs.get("appVersionState") or attrs.get("appStoreState")


def ensure_version(client, app_id, release):
    versions = client.list_all(f"/v1/apps/{app_id}/appStoreVersions",
                               params={"filter[platform]": "IOS", "limit": 50})
    REPORT["versions"] = [{"version": v["attributes"]["versionString"], "state": version_state(v)} for v in versions]
    has_live = any(version_state(v) in LIVE for v in versions)
    editable = [v for v in versions if version_state(v) in EDITABLE]
    wanted = release["versionString"]
    if editable:
        version = editable[0]
        if version["attributes"]["versionString"] != wanted:
            if WRITE:
                client.call("PATCH", f"/v1/appStoreVersions/{version['id']}", body={"data": {
                    "type": "appStoreVersions", "id": version["id"], "attributes": {"versionString": wanted}}})
            act(f"renamed the editable version to {wanted}")
    else:
        if any(v["attributes"]["versionString"] == wanted for v in versions):
            raise RuntimeError(f"Version {wanted} exists and is not editable; raise versionString")
        if not WRITE:
            act(f"create version {wanted}")
            return None, has_live
        version = client.call("POST", "/v1/appStoreVersions", body={"data": {
            "type": "appStoreVersions",
            "attributes": {"platform": "IOS", "versionString": wanted, "copyright": release["copyright"],
                           "releaseType": "AFTER_APPROVAL"},
            "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}})["data"]
        act(f"created version {wanted}")
    attrs = version["attributes"]
    changes = {k: v for k, v in {"copyright": release["copyright"], "releaseType": "AFTER_APPROVAL"}.items()
               if attrs.get(k) != v}
    if changes:
        if WRITE:
            client.call("PATCH", f"/v1/appStoreVersions/{version['id']}", body={"data": {
                "type": "appStoreVersions", "id": version["id"], "attributes": changes}})
        act("set " + ", ".join(sorted(changes)))
    REPORT["version"] = {"id": version["id"], "version": wanted, "state": version_state(version), "first_release": not has_live}
    return version, has_live


def upsert(client, kind, existing, attributes, relationship, parent_id, label):
    """Create a localization or PATCH only the fields that differ."""
    if existing is None:
        if WRITE:
            client.call("POST", f"/v1/{kind}", body={"data": {
                "type": kind, "attributes": attributes,
                "relationships": {relationship: {"data": {"type": relationship + "s", "id": parent_id}}}}})
        act(f"created {label}")
        return
    current = existing["attributes"]
    changes = {k: v for k, v in attributes.items() if k != "locale" and current.get(k) != v}
    if changes:
        if WRITE:
            client.call("PATCH", f"/v1/{kind}/{existing['id']}", body={"data": {
                "type": kind, "id": existing["id"], "attributes": changes}})
        act(f"updated {label}: {', '.join(sorted(changes))}")


def ensure_version_localizations(client, version, has_live, release, texts):
    if version is None:
        return {}
    have = {l["attributes"]["locale"]: l for l in client.list_all(
        f"/v1/appStoreVersions/{version['id']}/appStoreVersionLocalizations", params={"limit": 50})}
    for locale, text in texts.items():
        attributes = {"locale": locale, "description": description_for(text), "keywords": text["keywords"],
                      "promotionalText": text["promo"], "supportUrl": release["supportUrl"],
                      "marketingUrl": release["marketingUrl"]}
        if has_live:
            attributes["whatsNew"] = text["whatsNew"]
        upsert(client, "appStoreVersionLocalizations", have.get(locale), attributes, "appStoreVersion",
               version["id"], f"version text {locale}")
    if WRITE:
        have = {l["attributes"]["locale"]: l for l in client.list_all(
            f"/v1/appStoreVersions/{version['id']}/appStoreVersionLocalizations", params={"limit": 50})}
    return have


def editable_app_info(client, app_id):
    infos = client.list_all(f"/v1/apps/{app_id}/appInfos")
    def state(info):
        a = info["attributes"]
        return a.get("state") or a.get("appStoreState") or ""
    for info in infos:
        if state(info) not in ("READY_FOR_DISTRIBUTION", "READY_FOR_SALE", "REPLACED_WITH_NEW_INFO"):
            return info
    return infos[0]


def ensure_app_info(client, app, release, texts):
    info = editable_app_info(client, app["id"])
    have = {l["attributes"]["locale"]: l for l in client.list_all(
        f"/v1/appInfos/{info['id']}/appInfoLocalizations", params={"limit": 50})}
    for locale, text in texts.items():
        upsert(client, "appInfoLocalizations", have.get(locale),
               {"locale": locale, "name": text["name"], "subtitle": text["subtitle"],
                "privacyPolicyUrl": release["privacyPolicyUrl"]},
               "appInfo", info["id"], f"app info {locale}")
    # Category
    current = client.call("GET", f"/v1/appInfos/{info['id']}", params={
        "include": "primaryCategory,primarySubcategoryOne,primarySubcategoryTwo"})["data"]["relationships"]
    rel_ids = {name: (current.get(name, {}).get("data") or {}).get("id") for name in
               ("primaryCategory", "primarySubcategoryOne", "primarySubcategoryTwo")}
    wanted = {"primaryCategory": release["primaryCategory"],
              "primarySubcategoryOne": release["subcategories"][0],
              "primarySubcategoryTwo": release["subcategories"][1]}
    if rel_ids != wanted:
        if WRITE:
            client.call("PATCH", f"/v1/appInfos/{info['id']}", body={"data": {
                "type": "appInfos", "id": info["id"], "relationships": {
                    k: {"data": {"type": "appCategories", "id": v}} for k, v in wanted.items()}}})
        act("set category " + "/".join(wanted.values()))
    # Age rating
    declaration = client.call("GET", f"/v1/appInfos/{info['id']}/ageRatingDeclaration", allow_404=True)
    if declaration:
        patch = age_rating_patch(declaration["data"]["attributes"])
        if patch:
            if WRITE:
                try:
                    client.call("PATCH", f"/v1/ageRatingDeclarations/{declaration['data']['id']}", body={"data": {
                        "type": "ageRatingDeclarations", "id": declaration["data"]["id"], "attributes": patch}})
                except base.ApiError:
                    # Some fields can be retired by Apple; set what is accepted one at a time.
                    for key, value in patch.items():
                        try:
                            client.call("PATCH", f"/v1/ageRatingDeclarations/{declaration['data']['id']}", body={
                                "data": {"type": "ageRatingDeclarations", "id": declaration["data"]["id"],
                                         "attributes": {key: value}}})
                        except base.ApiError as exc:
                            warn(f"age rating {key} refused ({exc.args[0][:160] if exc.args else 'error'})")
            act("set age rating answers: " + ", ".join(sorted(patch)))
    else:
        warn("no age rating declaration found on the app info")
    # Content rights
    if app["attributes"].get("contentRightsDeclaration") != release["contentRightsDeclaration"]:
        if WRITE:
            client.call("PATCH", f"/v1/apps/{app['id']}", body={"data": {
                "type": "apps", "id": app["id"], "attributes": {
                    "contentRightsDeclaration": release["contentRightsDeclaration"]}}})
        act("set content rights declaration")


def ensure_free_price(client, app_id):
    schedule = client.call("GET", f"/v1/apps/{app_id}/appPriceSchedule", allow_404=True)
    if schedule and schedule.get("data"):
        # An app that never had a price answers the schedule with its own id and 404s here.
        prices = client.call("GET", f"/v1/appPriceSchedules/{schedule['data']['id']}/manualPrices",
                             params={"include": "appPricePoint", "limit": 50}, allow_404=True) or {}
        points = [i for i in prices.get("included", []) if i["type"] == "appPricePoints"]
        customer = sorted({p["attributes"].get("customerPrice") for p in points})
        REPORT["price"] = customer
        if customer and all(float(c) == 0 for c in customer):
            return
    free = [p for p in client.list_all(f"/v1/apps/{app_id}/appPricePoints",
                                       params={"filter[territory]": "USA", "limit": 200})
            if float(p["attributes"]["customerPrice"]) == 0]
    if not free:
        raise RuntimeError("No free US price point found")
    if WRITE:
        client.call("POST", "/v1/appPriceSchedules", body={
            "data": {"type": "appPriceSchedules", "relationships": {
                "app": {"data": {"type": "apps", "id": app_id}},
                "baseTerritory": {"data": {"type": "territories", "id": "USA"}},
                "manualPrices": {"data": [{"type": "appPrices", "id": "${free}"}]}}},
            "included": [{"type": "appPrices", "id": "${free}", "attributes": {"startDate": None},
                          "relationships": {"appPricePoint": {"data": {"type": "appPricePoints", "id": free[0]["id"]}}}}]})
    act("set the app price to free")


def ensure_availability(client, app_id, excluded=()):
    current = client.call("GET", f"/v1/apps/{app_id}/appAvailabilityV2", allow_404=True)
    if current and current.get("data"):
        try:
            terr = client.list_all(f"/v2/appAvailabilities/{current['data']['id']}/territoryAvailabilities",
                                   params={"limit": 200, "include": "territory"})
        except base.ApiError as exc:
            if getattr(exc, "status", None) != 404:
                raise
            terr = []
        if terr:
            # Territories the release leaves out (China mainland needs a game approval number).
            for t in terr:
                code = t["id"].split("_")[0] if "_" in t["id"] else None
                territory = (t.get("relationships", {}).get("territory", {}).get("data") or {}).get("id") or code
                if territory in excluded and t["attributes"].get("available"):
                    if WRITE:
                        client.call("PATCH", f"/v1/territoryAvailabilities/{t['id']}", body={"data": {
                            "type": "territoryAvailabilities", "id": t["id"], "attributes": {"available": False}}})
                    t["attributes"]["available"] = False
                    act(f"removed the app from {territory}")
            available = sum(1 for t in terr if t["attributes"].get("available"))
            REPORT["availability"] = {"available": available, "total": len(terr),
                                      "newTerritories": current["data"]["attributes"].get("availableInNewTerritories")}
            if available < len(terr) - len(excluded):
                warn(f"app is available in {available} of {len(terr)} territories; left as set")
            return
    territories = client.list_all("/v1/territories", params={"limit": 200})
    if WRITE:
        client.call("POST", "/v2/appAvailabilities", body={
            "data": {"type": "appAvailabilities", "attributes": {"availableInNewTerritories": True},
                     "relationships": {"app": {"data": {"type": "apps", "id": app_id}},
                                       "territoryAvailabilities": {"data": [
                                           {"type": "territoryAvailabilities", "id": "${" + t["id"] + "}"}
                                           for t in territories]}}},
            "included": [{"type": "territoryAvailabilities", "id": "${" + t["id"] + "}",
                          "attributes": {"available": t["id"] not in excluded},
                          "relationships": {"territory": {"data": {"type": "territories", "id": t["id"]}}}}
                         for t in territories]})
    act(f"made the app available in {len(territories) - len(excluded)} of {len(territories)} territories")


def screenshot_plan(existing, wanted):
    """existing: [(id, md5)], wanted: [(name, bytes)] -> True when the set must be replaced."""
    return [md5 for _, md5 in existing] != [hashlib.md5(data).hexdigest() for _, data in wanted]


def ensure_screenshots(client, localizations, shots):
    uploaded = []
    for (locale, display), files in sorted(shots.items()):
        loc = localizations.get(locale)
        if loc is None:
            act(f"screenshots {locale} {display} (after its localization exists)")
            continue
        sets = client.list_all(f"/v1/appStoreVersionLocalizations/{loc['id']}/appScreenshotSets")
        found = [s for s in sets if s["attributes"]["screenshotDisplayType"] == display]
        existing = []
        if found:
            existing = [(s["id"], s["attributes"].get("sourceFileChecksum"))
                        for s in client.list_all(f"/v1/appScreenshotSets/{found[0]['id']}/appScreenshots")]
        if not screenshot_plan(existing, files):
            continue
        act(f"replaced {len(existing)} with {len(files)} screenshots for {locale} {display}")
        if not WRITE:
            continue
        if found:
            set_id = found[0]["id"]
        else:
            set_id = client.call("POST", "/v1/appScreenshotSets", body={"data": {
                "type": "appScreenshotSets", "attributes": {"screenshotDisplayType": display},
                "relationships": {"appStoreVersionLocalization": {"data": {
                    "type": "appStoreVersionLocalizations", "id": loc["id"]}}}}})["data"]["id"]
        for shot_id, _ in existing:
            client.call("DELETE", f"/v1/appScreenshots/{shot_id}")
        order = []
        for name, data in files:
            reserved = client.call("POST", "/v1/appScreenshots", body={"data": {
                "type": "appScreenshots", "attributes": {"fileName": name, "fileSize": len(data)},
                "relationships": {"appScreenshotSet": {"data": {"type": "appScreenshotSets", "id": set_id}}}}})["data"]
            for operation in base.ordered_upload_operations(reserved["attributes"]["uploadOperations"], len(data)):
                client.upload(operation, data)
            client.call("PATCH", f"/v1/appScreenshots/{reserved['id']}", body={"data": {
                "type": "appScreenshots", "id": reserved["id"],
                "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(data).hexdigest()}}})
            order.append(reserved["id"])
            uploaded.append((reserved["id"], f"{locale}/{name}"))
        client.call("PATCH", f"/v1/appScreenshotSets/{set_id}/relationships/appScreenshots",
                    body={"data": [{"type": "appScreenshots", "id": i} for i in order]})
    # Wait for Apple to process what was uploaded.
    deadline = time.time() + 600
    pending = dict(uploaded)
    while pending and time.time() < deadline:
        for shot_id in list(pending):
            state = (client.call("GET", f"/v1/appScreenshots/{shot_id}")["data"]["attributes"]
                     .get("assetDeliveryState") or {}).get("state")
            if state == "COMPLETE":
                pending.pop(shot_id)
            elif state == "FAILED":
                warn(f"screenshot {pending.pop(shot_id)} failed processing")
        if pending:
            time.sleep(10)
    for name in pending.values():
        warn(f"screenshot {name} still processing")
    REPORT["screenshots_uploaded"] = len(uploaded)


def ensure_review_detail(client, version, release):
    if version is None:
        return
    detail = client.call("GET", f"/v1/appStoreVersions/{version['id']}/appStoreReviewDetail", allow_404=True)
    wanted = {"notes": release["reviewNotes"], "demoAccountRequired": False}
    if detail and detail.get("data"):
        current = detail["data"]["attributes"]
        changes = {k: v for k, v in wanted.items() if current.get(k) != v}
        missing = [k for k in REVIEW_KEYS if not current.get(k)]
        if missing:
            contact = previous_review_contact(client, version)
            if contact:
                changes.update(contact)
            else:
                warn("review contact is missing " + ", ".join(missing) + "; fill it in App Store Connect")
        if changes:
            if WRITE:
                client.call("PATCH", f"/v1/appStoreReviewDetails/{detail['data']['id']}", body={"data": {
                    "type": "appStoreReviewDetails", "id": detail["data"]["id"], "attributes": changes}})
            act("updated review details: " + ", ".join(sorted(k for k in changes if not k.startswith("contact")) + (["contact"] if any(k.startswith("contact") for k in changes) else [])))
        return
    contact = previous_review_contact(client, version)
    if contact is None:
        warn("no review contact to reuse; fill the App Review contact in App Store Connect")
    if WRITE:
        client.call("POST", "/v1/appStoreReviewDetails", body={"data": {
            "type": "appStoreReviewDetails", "attributes": {**wanted, **(contact or {})},
            "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": version["id"]}}}}})
    act("created review details" + (" with the team's existing review contact" if contact else ""))


REVIEW_KEYS = ("contactFirstName", "contactLastName", "contactPhone", "contactEmail")


def previous_review_contact(client, version):
    """Reuse the App Review contact the team already gave Apple: this app's beta review details,
    then the newest complete review details of another app on the same team. Only the source app's
    name is reported, never the contact itself."""
    app_id = REPORT.get("app_id")
    beta = client.call("GET", f"/v1/apps/{app_id}/betaAppReviewDetail", allow_404=True)
    if beta and beta.get("data"):
        a = beta["data"]["attributes"]
        if all(a.get(k) for k in REVIEW_KEYS):
            REPORT["review_contact_source"] = "this app's TestFlight review details"
            return {k: a[k] for k in REVIEW_KEYS}
    for other in client.list_all("/v1/apps", params={"limit": 200}):
        if other["id"] == app_id:
            continue
        versions = client.call("GET", f"/v1/apps/{other['id']}/appStoreVersions",
                               params={"filter[platform]": "IOS", "limit": 5}).get("data", [])
        for v in versions:
            detail = client.call("GET", f"/v1/appStoreVersions/{v['id']}/appStoreReviewDetail", allow_404=True)
            a = (detail or {}).get("data", {}).get("attributes", {}) if detail else {}
            if all(a.get(k) for k in REVIEW_KEYS):
                REPORT["review_contact_source"] = f"review details of {other['attributes'].get('name', 'another team app')}"
                return {k: a[k] for k in REVIEW_KEYS}
    return None


def submit(client, app_id, version):
    if version is None:
        raise RuntimeError("No editable version to submit")
    if not BUILD_NUMBER.isdigit():
        raise RuntimeError("submit needs BUILD_NUMBER")
    builds = client.call("GET", "/v1/builds", params={
        "filter[app]": app_id, "filter[version]": BUILD_NUMBER,
        "filter[preReleaseVersion.version]": version["attributes"]["versionString"],
        "filter[preReleaseVersion.platform]": "IOS", "limit": 5})["data"]
    if len(builds) != 1:
        raise RuntimeError(f"Expected one build {BUILD_NUMBER} for version {version['attributes']['versionString']}")
    build = builds[0]
    if build["attributes"].get("processingState") != "VALID":
        raise RuntimeError(f"Build {BUILD_NUMBER} is {build['attributes'].get('processingState')}, not VALID")
    if build["attributes"].get("usesNonExemptEncryption") is None:
        client.call("PATCH", f"/v1/builds/{build['id']}", body={"data": {
            "type": "builds", "id": build["id"], "attributes": {"usesNonExemptEncryption": False}}})
        act("answered export compliance: no non-exempt encryption")
    attached = client.call("GET", f"/v1/appStoreVersions/{version['id']}/relationships/build").get("data")
    if not attached or attached.get("id") != build["id"]:
        client.call("PATCH", f"/v1/appStoreVersions/{version['id']}/relationships/build",
                    body={"data": {"type": "builds", "id": build["id"]}})
        act(f"attached build {BUILD_NUMBER}")
    # Open (or reuse) a review submission with the version in it.
    open_submissions = [s for s in client.list_all("/v1/reviewSubmissions", params={
        "filter[app]": app_id, "filter[platform]": "IOS", "limit": 20})
        if s["attributes"].get("state") in ("READY_FOR_REVIEW",)]
    submission = open_submissions[0] if open_submissions else client.call("POST", "/v1/reviewSubmissions", body={
        "data": {"type": "reviewSubmissions", "attributes": {"platform": "IOS"},
                 "relationships": {"app": {"data": {"type": "apps", "id": app_id}}}}})["data"]
    items = client.list_all(f"/v1/reviewSubmissions/{submission['id']}/items", params={"include": "appStoreVersion"})
    if not any((i["relationships"].get("appStoreVersion", {}).get("data") or {}).get("id") == version["id"] for i in items):
        client.call("POST", "/v1/reviewSubmissionItems", body={"data": {
            "type": "reviewSubmissionItems", "relationships": {
                "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": submission["id"]}},
                "appStoreVersion": {"data": {"type": "appStoreVersions", "id": version["id"]}}}}})
        act("added the version to a review submission")
    # The first purchase goes to review together with the version: its In-App Purchase version
    # (API 4.4.1+) is added as a second item of the same review submission. If Apple refuses that
    # item, nothing is submitted, so the app is never reviewed without its purchase.
    iaps = [i for i in client.list_all(f"/v1/apps/{app_id}/inAppPurchasesV2", params={"limit": 200})
            if i["attributes"]["productId"] == IAP_PRODUCT_ID]
    if len(iaps) != 1:
        raise RuntimeError("Full game purchase not found")
    iap_state = iaps[0]["attributes"].get("state")
    REPORT["iap_state_before"] = iap_state
    if iap_state in ("READY_TO_SUBMIT", "PREPARE_FOR_SUBMISSION"):
        versions = client.list_all(f"/v2/inAppPurchases/{iaps[0]['id']}/versions")
        REPORT["iap_versions"] = [v["attributes"].get("state") for v in versions]
        draft = [v for v in versions if v["attributes"].get("state") in ("PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW")]
        if not draft:
            raise RuntimeError("Full game has no draft In-App Purchase version to submit; version not sent")
        items = client.list_all(f"/v1/reviewSubmissions/{submission['id']}/items",
                                params={"include": "appStoreVersion,inAppPurchaseVersion"})
        has_iap = any((i["relationships"].get("inAppPurchaseVersion", {}).get("data") or {}).get("id") == draft[0]["id"]
                      for i in items)
        if not has_iap:
            try:
                client.call("POST", "/v1/reviewSubmissionItems", body={"data": {
                    "type": "reviewSubmissionItems", "relationships": {
                        "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": submission["id"]}},
                        "inAppPurchaseVersion": {"data": {"type": "inAppPurchaseVersions", "id": draft[0]["id"]}}}}})
                act("added Full game to the review submission")
            except base.ApiError as exc:
                raise RuntimeError("Apple refused Full game as a submission item; version not sent: "
                                   + (exc.args[0][-900:] if exc.args else "error")) from None
    elif iap_state not in ("WAITING_FOR_REVIEW", "IN_REVIEW", "APPROVED"):
        raise RuntimeError(f"Full game is {iap_state}; fix it before submitting the version")
    try:
        client.call("PATCH", f"/v1/reviewSubmissions/{submission['id']}", body={"data": {
            "type": "reviewSubmissions", "id": submission["id"], "attributes": {"submitted": True}}})
    except base.ApiError as exc:
        raise RuntimeError("App Review refused the submission: "
                           + (exc.args[0][-1500:] if exc.args else "error")) from None
    act("sent the version to App Review")
    REPORT["submission"] = submission["id"]


def main():
    if OPERATION not in ("audit", "metadata", "submit"):
        raise RuntimeError("OPERATION must be audit, metadata or submit")
    release, texts, shots = load_inputs()
    REPORT["locales"] = sorted(texts)
    REPORT["screenshot_sets"] = len(shots)
    client = base.Client()
    app = find_app(client)
    REPORT["app_id"] = app["id"]
    version, has_live = ensure_version(client, app["id"], release)
    localizations = ensure_version_localizations(client, version, has_live, release, texts)
    ensure_app_info(client, app, release, texts)
    ensure_free_price(client, app["id"])
    ensure_availability(client, app["id"], tuple(release.get("excludedTerritories", [])))
    ensure_screenshots(client, localizations, shots)
    ensure_review_detail(client, version, release)
    warn("App Privacy has no API: confirm 'Data Not Collected' is published in App Store Connect")
    if OPERATION == "submit":
        submit(client, app["id"], version)


if __name__ == "__main__":
    try:
        main()
        REPORT["result"] = "ok"
    except Exception as exc:  # noqa: BLE001 - the report must always be written
        REPORT["result"] = "error"
        REPORT["error"] = f"{type(exc).__name__}: {exc}"[:2000]
    print(json.dumps(REPORT, indent=1, ensure_ascii=False))
    sys.exit(0 if REPORT["result"] == "ok" else 1)
