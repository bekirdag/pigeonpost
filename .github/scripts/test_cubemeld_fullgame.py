#!/usr/bin/env python3
"""Offline checks for cubemeld_fullgame.py: price planning against a fake App Store Connect."""

import os
import sys
from decimal import Decimal

os.environ.setdefault("KEY", "unused")
os.environ.setdefault("KEY_ID", "unused")
os.environ.setdefault("ISSUER_ID", "unused")
sys.path.insert(0, os.path.dirname(__file__))
import cubemeld_fullgame as fg  # noqa: E402


class FakeClient:
    """USA has every US$0.99 step; TUR has whole lira; DEU has euro .99 steps."""

    def list_all(self, path, params=None):
        territory = (params or {}).get("filter[territory]")
        if path.endswith("/pricePoints"):
            if territory == "USA":
                return [{"id": f"us{c}", "attributes": {"customerPrice": f"{c}.99"}} for c in range(0, 20)]
            if territory == "TUR":
                return [{"id": f"tr{c}", "attributes": {"customerPrice": f"{c}.00"}} for c in range(1, 400)]
            if territory == "DEU":
                return [{"id": f"de{c}", "attributes": {"customerPrice": f"{c}.99"}} for c in range(0, 20)]
        if "/equalizations" in path:
            return [
                {"attributes": {"customerPrice": "199.99"}, "relationships": {"territory": {"data": {"id": "TUR"}}}},
                {"attributes": {"customerPrice": "5.99"}, "relationships": {"territory": {"data": {"id": "DEU"}}}},
                {"attributes": {"customerPrice": "5.99"}, "relationships": {"territory": {"data": {"id": "NLD"}}}},
            ]
        raise AssertionError(path)


def main():
    plan = fg.plan_prices(
        FakeClient(), "iap", Decimal("4.99"),
        {"TUR": Decimal("0.46"), "DEU": Decimal("0.81"), "NLD": Decimal("1.0")},
        Decimal("1.0"), ["USA", "TUR", "DEU", "NLD"])
    assert plan["USA"][0] == "us4", plan["USA"]
    # 199.99 lira x 0.46 = 91.99 -> nearest whole-lira point 92
    assert plan["TUR"][1] == Decimal("92.00"), plan["TUR"]
    # 5.99 euro x 0.81 = 4.85 -> 4.99
    assert plan["DEU"][1] == Decimal("4.99"), plan["DEU"]
    # factor 1: Apple's own equalization is kept, no manual price
    assert "NLD" not in plan
    assert fg.nearest([(Decimal("1.99"), "a"), (Decimal("2.99"), "b")], Decimal("2.49"))[1] == "a"
    print("cubemeld_fullgame price planning OK")


if __name__ == "__main__":
    main()
