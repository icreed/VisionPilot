"""Tiny bundled labelled sets, one per built-in preset, for ``make eval`` and tests.

Scene descriptions are invented and contain no real people or places. They are small on purpose:
the point is that the harness runs offline with no model, not that these sets measure quality.
"""

from __future__ import annotations

from typing import Any

#: preset id -> prompt, threshold and ``(description, expected)`` items.
FIXTURES: dict[str, dict[str, Any]] = {
    "person_in_zone": {
        "prompt": "a person walking inside the driveway zone",
        "threshold": 0.3,
        "items": [
            ("person walking across the driveway zone", True),
            ("a person standing inside the driveway zone near the car", True),
            ("person walking up the driveway zone at dusk", True),
            ("a person crossing the driveway zone with a bag", True),
            ("cat sitting on the lawn", False),
            ("empty driveway with parked car", False),
            ("tree branches moving in the wind", False),
            ("delivery van stopped on the street", False),
        ],
    },
    "loitering": {
        "prompt": "a person loitering lingering near the entrance for a long time",
        "threshold": 0.3,
        "items": [
            ("person loitering near the entrance for several minutes", True),
            ("a person lingering by the entrance and pacing", True),
            ("person standing near the entrance for a long time", True),
            ("two people lingering near the entrance door", True),
            ("person walking quickly past the shop window", False),
            ("empty entrance with closed door", False),
            ("bicycle leaning on the wall", False),
            ("rain falling on the pavement", False),
        ],
    },
    "fall_detected": {
        "prompt": "a person has fallen and is lying on the floor",
        "threshold": 0.3,
        "items": [
            ("a person has fallen and is lying on the floor", True),
            ("person fell in the hallway and lies on the floor", True),
            ("elderly person lying on the floor after a fall", True),
            ("person collapsed and is lying on the kitchen floor", True),
            ("person sitting on the sofa watching television", False),
            ("person walking along the hallway", False),
            ("dog sleeping on the rug", False),
            ("empty kitchen with the light on", False),
        ],
    },
}
