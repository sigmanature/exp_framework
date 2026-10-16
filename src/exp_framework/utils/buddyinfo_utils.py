"""Periodic /proc/buddyinfo capture from Android devices."""

from __future__ import annotations

from typing import Dict, List



MAX_ORDER = 10


def parse_buddyinfo(text: str) -> Dict[str, List[int]]:
    zones: Dict[str, List[int]] = {}
    for line in text.splitlines():
        tokens = line.strip().split()
        if len(tokens) < 4:
            continue
        # /proc/buddyinfo format:
        #   Node <N>, zone <Name>  <order_0>  <order_1>  ...
        node_str = tokens[1].rstrip(",")
        zone_name = tokens[3]

        orders: List[int] = []
        for token in tokens[4:]:
            try:
                orders.append(int(token))
            except ValueError:
                pass

        if not orders:
            continue

        label = zone_name
        if zone_name in zones:
            label = f"{zone_name}_node{node_str}"
        zones[label] = orders

    return zones


def flatten_buddyinfo_for_csv(zones: Dict[str, List[int]]) -> Dict[str, int]:
    flat: Dict[str, int] = {}
    for zone_label, orders in zones.items():
        for i, count in enumerate(orders):
            flat[f"{zone_label}_order_{i}"] = count
    return flat


# ---------------------------------------------------------------------------
# Combined buddyinfo + THP counter sampling
# ---------------------------------------------------------------------------

