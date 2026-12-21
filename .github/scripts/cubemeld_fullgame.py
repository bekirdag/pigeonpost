#!/usr/bin/env python3
"""Audit or provision Cubemeld's one in-app purchase, "Full game" (a non-consumable).

Cubemeld went free-to-play on 2026-12-21 (its repo: docs/planning/cubemeld_free_to_play_launch_plan.md).
The Cubemeld checkout at the pinned source_ref is the source of truth:

  fastlane/iap_products.json            the product, its localizations and review note
  fastlane/pricing/fullgame_prices.json the price factor per country (World Bank price levels)
  fastlane/iap_review_screenshot.json   the review screenshot and its SHA-256

OPERATION=audit (default) only reads. OPERATION=apply:
  1. creates the product if it is missing (never changes its type or product ID);
  2. adds missing localizations and updates drifted name/description text;
  3. makes it available in every territory (and new ones);
  4. sets a price schedule: US$ base price, and in every other territory Apple's own equalized
     price for that base multiplied by the country's factor, snapped to the nearest price point
     Apple offers there. Rerunning with an unchanged table is a no-op;
  5. uploads the review screenshot if none is attached.
OPERATION=delete_gold_drafts deletes the five Gold consumables from the 2026-08 design, only while
they are still unsubmitted drafts (READY_TO_SUBMIT / MISSING_METADATA). Nothing else is deleted.

Secrets stay in memory; only a sanitized JSON report is printed.
"""

import hashlib
import json
import os
import sys
import time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import cubemeld_iap as base  # noqa: E402  (token minting, API client, PNG + upload checks)

EXPECTED_BUNDLE_ID = "com.wodo.gamehub"
PRODUCT_ID = "com.wodo.gamehub.fullgame"
GOLD_DRAFT_IDS = [
    "com.bekirdag.cubeio.gold.100",
    "com.bekirdag.cubeio.gold.1000",
    "com.bekirdag.cubeio.gold.10000",
    "com.bekirdag.cubeio.gold.100000",
    "com.bekirdag.cubeio.gold.1000000",
]
DELETABLE_STATES = {"MISSING_METADATA", "READY_TO_SUBMIT"}
OPERATION = os.environ.get("OPERATION", "audit")
ROOT = Path(os.environ.get("CUBEMELD_ROOT", "cubemeld"))
REPORT = {"operation": OPERATION, "product": PRODUCT_ID, "actions": [], "warnings": []}


def act(message):
    REPORT["actions"].append(message)


def warn(message):
    REPORT["warnings"].append(message)


def load_inputs():
    manifest = json.loads((ROOT / "fastlane/iap_products.json").read_text())
    products = manifest.get("products", [])
    if [p.get("productID") for p in products] != [PRODUCT_ID]:
        raise RuntimeError("iap_products.json must list exactly the Full game product")
    product = products[0]
    if product.get("type") != "NON_CONSUMABLE":
        raise RuntimeError("Full game must be NON_CONSUMABLE")
    for locale, text in product["localizations"].items():
        if not (0 < len(text["name"]) <= 35 and 0 < len(text["description"]) <= 55):
            raise RuntimeError(f"{locale}: name must be 1-35 and description 1-55 characters")
    prices_path = (ROOT / "fastlane" / product["pricesFile"]).resolve()
    prices_path.relative_to(ROOT.resolve())
    prices = json.loads(prices_path.read_text())
    if prices.get("baseUSD") != product["basePriceUSD"]:
        raise RuntimeError("Price table and manifest disagree on the US base price")
    factors = {row["iso3"]: Decimal(str(row["factor"])) for row in prices["countries"].values()}
    for iso3, factor in factors.items():
        if not (Decimal(str(prices["floor"])) <= factor <= Decimal(str(prices["ceiling"]))):
            raise RuntimeError(f"{iso3}: factor {factor} is outside the table's floor/ceiling")
    return product, Decimal(product["basePriceUSD"]), factors, Decimal(str(prices.get("defaultFactor", 1)))


def find_app(client):
    apps = client.call("GET", "/v1/apps", params={"filter[bundleId]": EXPECTED_BUNDLE_ID})["data"]
    if len(apps) != 1:
        raise RuntimeError("Expected exactly one App Store Connect app for com.wodo.gamehub")
    return apps[0]["id"]


def find_iaps(client, app_id):
    return client.list_all(f"/v1/apps/{app_id}/inAppPurchasesV2", params={"limit": 200})


def ensure_product(client, app_id, product):
    existing = [i for i in find_iaps(client, app_id) if i["attributes"]["productId"] == PRODUCT_ID]
    if existing:
        iap = existing[0]
        attrs = iap["attributes"]
        if attrs["inAppPurchaseType"] != "NON_CONSUMABLE":
            raise RuntimeError(f"{PRODUCT_ID} exists with type {attrs['inAppPurchaseType']}")
        REPORT["state"] = attrs.get("state")
        changes = {}
        if attrs.get("reviewNote") != product["reviewNote"]:
            changes["reviewNote"] = product["reviewNote"]
        if attrs.get("familySharable") is not True and product.get("familySharable"):
            changes["familySharable"] = True
        if changes and OPERATION == "apply":
            client.call("PATCH", f"/v2/inAppPurchases/{iap['id']}", body={"data": {
                "type": "inAppPurchases", "id": iap["id"], "attributes": changes}})
            act(f"updated {', '.join(sorted(changes))}")
        elif changes:
            act(f"would update {', '.join(sorted(changes))}")
        return iap["id"]
    if OPERATION != "apply":
        act("would create the product")
        return None
    created = client.call("POST", "/v2/inAppPurchases", body={"data": {
        "type": "inAppPurchases",
        "attributes": {
            "name": product["referenceName"],
            "productId": PRODUCT_ID,
            "inAppPurchaseType": "NON_CONSUMABLE",
            "reviewNote": product["reviewNote"],
            "familySharable": bool(product.get("familySharable")),
        },
        "relationships": {"app": {"data": {"type": "apps", "id": app_id}}},
    }})
    act("created the product")
    REPORT["state"] = created["data"]["attributes"].get("state")
    return created["data"]["id"]


def ensure_localizations(client, iap_id, product):
    have = {l["attributes"]["locale"]: l for l in client.list_all(
        f"/v2/inAppPurchases/{iap_id}/inAppPurchaseLocalizations", params={"limit": 50})}
    for locale, text in product["localizations"].items():
        current = have.get(locale)
        if current is None:
            if OPERATION == "apply":
                client.call("POST", "/v1/inAppPurchaseLocalizations", body={"data": {
                    "type": "inAppPurchaseLocalizations",
                    "attributes": {"locale": locale, "name": text["name"], "description": text["description"]},
                    "relationships": {"inAppPurchaseV2": {"data": {"type": "inAppPurchases", "id": iap_id}}},
                }})
            act(f"{'added' if OPERATION == 'apply' else 'would add'} {locale}")
        elif (current["attributes"]["name"], current["attributes"].get("description")) != (
                text["name"], text["description"]):
            if OPERATION == "apply":
                client.call("PATCH", f"/v1/inAppPurchaseLocalizations/{current['id']}", body={"data": {
                    "type": "inAppPurchaseLocalizations", "id": current["id"],
                    "attributes": {"name": text["name"], "description": text["description"]}}})
            act(f"{'updated' if OPERATION == 'apply' else 'would update'} {locale}")


def all_territories(client):
    return [t["id"] for t in client.list_all("/v1/territories", params={"limit": 200})]


def ensure_availability(client, iap_id, territories):
    current = client.call("GET", f"/v2/inAppPurchases/{iap_id}/inAppPurchaseAvailability", allow_404=True)
    if current and current.get("data"):
        avail_id = current["data"]["id"]
        listed = {t["id"] for t in client.list_all(
            f"/v1/inAppPurchaseAvailabilities/{avail_id}/availableTerritories", params={"limit": 200})}
        if listed >= set(territories) and current["data"]["attributes"].get("availableInNewTerritories"):
            return
    if OPERATION == "apply":
        client.call("POST", "/v1/inAppPurchaseAvailabilities", body={"data": {
            "type": "inAppPurchaseAvailabilities",
            "attributes": {"availableInNewTerritories": True},
            "relationships": {
                "inAppPurchase": {"data": {"type": "inAppPurchases", "id": iap_id}},
                "availableTerritories": {"data": [{"type": "territories", "id": t} for t in territories]},
            },
        }})
    act(f"{'made' if OPERATION == 'apply' else 'would make'} it available in {len(territories)} territories")


def price_points(client, iap_id, territory):
    """[(Decimal customerPrice, price point id)] for one territory, ascending."""
    rows = client.list_all(f"/v2/inAppPurchases/{iap_id}/pricePoints",
                           params={"filter[territory]": territory, "limit": 8000})
    points = [(Decimal(r["attributes"]["customerPrice"]), r["id"]) for r in rows]
    return sorted(p for p in points if p[0] > 0)


def nearest(points, target):
    return min(points, key=lambda p: (abs(p[0] - target), p[0]))


def plan_prices(client, iap_id, base_usd, factors, default_factor, territories):
    us_points = price_points(client, iap_id, "USA")
    base_point = next((p for p in us_points if p[0] == base_usd), None)
    if base_point is None:
        raise RuntimeError(f"US$ {base_usd} is not an Apple price point")
    equalized = {}
    for row in client.list_all(f"/v1/inAppPurchasePricePoints/{base_point[1]}/equalizations",
                               params={"include": "territory", "limit": 200}):
        territory = row["relationships"]["territory"]["data"]["id"]
        equalized[territory] = Decimal(row["attributes"]["customerPrice"])
    plan = {"USA": (base_point[1], base_usd, base_usd)}
    for territory in territories:
        if territory == "USA":
            continue
        if territory not in equalized:
            warn(f"{territory}: Apple gave no equalized price; left on Apple's automatic price")
            continue
        factor = factors.get(territory, default_factor)
        if territory not in factors:
            warn(f"{territory}: not in the price table; factor {default_factor}")
        target = (equalized[territory] * factor).quantize(Decimal("0.01"), ROUND_HALF_UP)
        if factor == 1:
            continue  # Apple's own equalization is already the right price
        points = price_points(client, iap_id, territory)
        if not points:
            warn(f"{territory}: no price points")
            continue
        chosen = nearest(points, target)
        plan[territory] = (chosen[1], chosen[0], target)
    return plan


def current_manual_prices(client, iap_id):
    schedule = client.call("GET", f"/v2/inAppPurchases/{iap_id}/iapPriceSchedule", allow_404=True)
    if not schedule or not schedule.get("data"):
        return {}
    rows = client.call("GET", f"/v1/inAppPurchasePriceSchedules/{schedule['data']['id']}/manualPrices",
                       params={"include": "inAppPurchasePricePoint,territory", "limit": 200})
    result = {}
    for row in rows.get("data", []):
        territory = row["relationships"]["territory"]["data"]["id"]
        point = row["relationships"]["inAppPurchasePricePoint"]["data"]["id"]
        result[territory] = point
    return result


def ensure_prices(client, iap_id, base_usd, factors, default_factor, territories):
    plan = plan_prices(client, iap_id, base_usd, factors, default_factor, territories)
    REPORT["prices"] = {t: {"price": str(p[1]), "target": str(p[2])} for t, p in sorted(plan.items())}
    wanted = {t: p[0] for t, p in plan.items()}
    if current_manual_prices(client, iap_id) == wanted:
        return
    if OPERATION != "apply":
        act(f"would set prices in {len(plan)} territories")
        return
    included, refs = [], []
    for n, (territory, point_id) in enumerate(sorted(wanted.items())):
        local_id = f"${{price{n}}}"
        refs.append({"type": "inAppPurchasePrices", "id": local_id})
        included.append({
            "type": "inAppPurchasePrices", "id": local_id,
            "attributes": {"startDate": None},
            "relationships": {"inAppPurchasePricePoint": {"data": {"type": "inAppPurchasePricePoints", "id": point_id}}},
        })
    client.call("POST", "/v1/inAppPurchasePriceSchedules", body={
        "data": {"type": "inAppPurchasePriceSchedules", "relationships": {
            "inAppPurchase": {"data": {"type": "inAppPurchases", "id": iap_id}},
            "baseTerritory": {"data": {"type": "territories", "id": "USA"}},
            "manualPrices": {"data": refs},
        }},
        "included": included,
    })
    act(f"set prices in {len(plan)} territories (others follow Apple's equalization)")


def ensure_review_screenshot(client, iap_id):
    manifest_path = ROOT / "fastlane/iap_review_screenshot.json"
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("productIDs") != [PRODUCT_ID]:
        raise RuntimeError("Review screenshot manifest must name only the Full game product")
    image = (manifest_path.parent / manifest["file"]).resolve()
    image.relative_to(ROOT.resolve())
    content = image.read_bytes()
    if hashlib.sha256(content).hexdigest() != manifest["sha256"]:
        raise RuntimeError("Review screenshot SHA-256 does not match its manifest")
    base._png_dimensions(content)
    existing = client.call("GET", f"/v2/inAppPurchases/{iap_id}/appStoreReviewScreenshot", allow_404=True)
    if existing and existing.get("data"):
        state = existing["data"]["attributes"].get("assetDeliveryState", {}).get("state")
        if state == "COMPLETE":
            return
        if OPERATION == "apply":
            client.call("DELETE", f"/v1/inAppPurchaseAppStoreReviewScreenshots/{existing['data']['id']}")
            act(f"removed an unfinished review screenshot ({state})")
    if OPERATION != "apply":
        act("would upload the review screenshot")
        return
    reserved = client.call("POST", "/v1/inAppPurchaseAppStoreReviewScreenshots", body={"data": {
        "type": "inAppPurchaseAppStoreReviewScreenshots",
        "attributes": {"fileName": image.name, "fileSize": len(content)},
        "relationships": {"inAppPurchaseV2": {"data": {"type": "inAppPurchases", "id": iap_id}}},
    }})["data"]
    for operation in base.ordered_upload_operations(reserved["attributes"]["uploadOperations"], len(content)):
        client.upload(operation, content)
    client.call("PATCH", f"/v1/inAppPurchaseAppStoreReviewScreenshots/{reserved['id']}", body={"data": {
        "type": "inAppPurchaseAppStoreReviewScreenshots", "id": reserved["id"],
        "attributes": {"uploaded": True, "sourceFileChecksum": hashlib.md5(content).hexdigest()}}})
    for _ in range(45):
        shot = client.call("GET", f"/v1/inAppPurchaseAppStoreReviewScreenshots/{reserved['id']}")
        state = shot["data"]["attributes"].get("assetDeliveryState", {}).get("state")
        if state == "COMPLETE":
            act("uploaded the review screenshot")
            return
        if state == "FAILED":
            raise RuntimeError("Apple rejected the review screenshot")
        time.sleep(2)
    warn("review screenshot still processing")


def delete_gold_drafts(client, app_id):
    for iap in find_iaps(client, app_id):
        attrs = iap["attributes"]
        if attrs["productId"] not in GOLD_DRAFT_IDS:
            continue
        if attrs.get("state") not in DELETABLE_STATES:
            warn(f"{attrs['productId']} is {attrs.get('state')}; left alone")
            continue
        client.call("DELETE", f"/v2/inAppPurchases/{iap['id']}")
        act(f"deleted draft {attrs['productId']}")


def main():
    client = base.Client()
    app_id = find_app(client)
    if OPERATION == "delete_gold_drafts":
        delete_gold_drafts(client, app_id)
    elif OPERATION in ("audit", "apply"):
        product, base_usd, factors, default_factor = load_inputs()
        iap_id = ensure_product(client, app_id, product)
        if iap_id:
            ensure_localizations(client, iap_id, product)
            territories = all_territories(client)
            ensure_availability(client, iap_id, territories)
            ensure_prices(client, iap_id, base_usd, factors, default_factor, territories)
            ensure_review_screenshot(client, iap_id)
            REPORT["iap_id"] = iap_id
    else:
        raise RuntimeError(f"Unknown OPERATION {OPERATION}")
    print(json.dumps(REPORT, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (base.ApiError, RuntimeError) as error:
        REPORT["error"] = str(error)[:1500]
        print(json.dumps(REPORT, indent=1, ensure_ascii=False))
        sys.exit(1)
