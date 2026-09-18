"""VisionPilot ingest worker.

Responsibilities, in cascade order:
  Stage 0   decode sampled frames and gate on motion
  buffer    keep a rolling window of stream-copied segments for retroactive clips
  publish   upload surviving frames and announce them on ``vp:candidates``
  clips     serve clip requests out of the ring buffer

Deliberately contains no model inference and no preset logic. Adding a detection rule
never requires a change here.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
