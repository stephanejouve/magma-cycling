"""Weather pack missing (#513) : tools not listed, structured answer if called.

Runs without magma-cycling-tools (Windows exe, plain Poetry install). The
absence is forced through ``sys.modules`` so the tests also hold where the
pack happens to be installed.
"""

from __future__ import annotations

import json
import sys

import pytest

from magma_cycling._mcp import _optional

WEATHER_TOOLS = {
    "get-weather-for-session",
    "get-weather-along-route",
    "get-rain-next-hour",
    "get-vigilance",
}


@pytest.fixture
def no_weather_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``import magma_cycling_tools`` fail, as on an install without the pack."""
    monkeypatch.setitem(sys.modules, "magma_cycling_tools", None)
    monkeypatch.setitem(sys.modules, "magma_cycling_tools.weather", None)


def _payload(result) -> dict:
    return json.loads(result[0].text)


def test_weather_available_is_false_without_the_pack(no_weather_pack) -> None:
    assert _optional.weather_available() is False


def test_no_weather_schema_without_the_pack(no_weather_pack) -> None:
    from magma_cycling._mcp.schemas import weather as schemas_weather

    assert schemas_weather.get_tools() == []


@pytest.mark.asyncio
async def test_list_tools_hides_the_weather_tools(no_weather_pack) -> None:
    from magma_cycling.mcp_server import list_tools

    names = {tool.name for tool in await list_tools()}
    assert names.isdisjoint(WEATHER_TOOLS)
    assert "get-week-details" in names  # the rest of the server is still listed


@pytest.mark.asyncio
async def test_rain_answers_unavailable_instead_of_raising(no_weather_pack) -> None:
    from magma_cycling._mcp.handlers.weather import handle_get_rain_next_hour

    data = _payload(await handle_get_rain_next_hour({"lat": 45.7, "lon": 3.4}))
    assert data["status"] == "unavailable"
    assert data["handler"] == "get-rain-next-hour"
    assert "magma-cycling-tools" in data["reason"]


@pytest.mark.asyncio
async def test_vigilance_answers_unavailable_instead_of_raising(no_weather_pack) -> None:
    from magma_cycling._mcp.handlers.weather import handle_get_vigilance

    data = _payload(await handle_get_vigilance({"departement": "63"}))
    assert data["status"] == "unavailable"
    assert data["handler"] == "get-vigilance"


@pytest.mark.asyncio
async def test_system_info_tells_the_weather_is_unavailable(no_weather_pack) -> None:
    from magma_cycling._mcp.handlers.admin import handle_system_info

    data = _payload(await handle_system_info({}))
    assert data["weather"] == {"available": False}


def test_weather_available_follows_find_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    """Present pack → True (the Docker image keeps its 4 tools)."""
    monkeypatch.setattr(_optional.importlib.util, "find_spec", lambda name: object())
    assert _optional.weather_available() is True
    from magma_cycling._mcp.schemas import weather as schemas_weather

    assert {t.name for t in schemas_weather.get_tools()} == WEATHER_TOOLS
