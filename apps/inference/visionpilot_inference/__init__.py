"""VisionPilot inference worker.

Executes InferencePlans produced by the TypeScript presets. Holds no preset logic of its
own: it resolves each plan stage's *capability* to a concrete model via the ModelRouter,
runs it, applies the plan's declarative gates for early exit, and publishes raw output for
the API to interpret.

Adding a detection rule requires no change in this package.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
