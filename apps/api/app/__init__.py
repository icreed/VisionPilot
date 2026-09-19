"""VisionPilot control plane.

Owns the database, the HTTP API, the live event feed, and the background pipeline
consumers. Detection rules and action handlers are *not* here — they live in
``visionpilot_core`` so the inference worker imports the identical code.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
