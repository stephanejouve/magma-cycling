"""Optional packs of the MCP server (#513).

The weather tools wrap ``magma_cycling_tools.weather``, a separate package
installed in the Docker image only. The Windows executable and a plain
Poetry install do not have it : the server must then neither list those
tools (the assistant would offer what it cannot do) nor fail with a raw
``ModuleNotFoundError`` when one is called anyway.
"""

from __future__ import annotations

import importlib.util

WEATHER_MODULE = "magma_cycling_tools.weather"

WEATHER_UNAVAILABLE_REASON = (
    "Pack météo non installé : les outils météo viennent du paquet optionnel "
    "magma-cycling-tools, absent de cette installation (exécutable Windows ou "
    "installation Poetry de base)."
)


def weather_available() -> bool:
    """Whether the optional weather pack can be imported here."""
    try:
        return importlib.util.find_spec(WEATHER_MODULE) is not None
    except (ImportError, ValueError):
        # find_spec imports the parent package : absent parent → ImportError.
        return False


def weather_unavailable_payload(handler: str) -> dict:
    """Structured answer of a weather handler when the pack is missing."""
    return {
        "status": "unavailable",
        "handler": handler,
        "reason": WEATHER_UNAVAILABLE_REASON,
    }
