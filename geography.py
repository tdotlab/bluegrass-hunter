import json
import math
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


DATA_PATH = (
    Path(__file__).resolve().parent / "data" / "kentucky_settlements.json"
)
STATE_NAME = "Kentucky"


class AnchorLocation(BaseModel):
    query: str
    display_name: str
    latitude: float
    longitude: float


class Settlement(BaseModel):
    name: str
    latitude: float
    longitude: float
    population: str | None = None
    county: str | None = None
    place_status: str | None = None
    searchable: bool = True
    sources: list[str] = Field(default_factory=list)
    source_types: list[str] = Field(default_factory=list)


class RegionExpansion(BaseModel):
    state: str
    dataset_generated_at: str
    anchors: list[AnchorLocation]
    settlements: list[Settlement]
    warnings: list[str] = Field(default_factory=list)
    source_notes: list[str] = Field(default_factory=list)


PLACE_PRIORITY = {
    "incorporated_place": 0,
    "census_designated_place": 1,
    "unincorporated_populated_place": 2,
}
SAME_PLACE_KM = 10


def _normalize_name(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _distance_km(first: dict[str, Any], second: dict[str, Any]) -> float:
    lat1, lon1, lat2, lon2 = (
        math.radians(float(item[key])) for item in (first, second) for key in ("latitude", "longitude")
    )
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(h))


def _merge_sources(settlements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per place.

    Most towns are in both sources: once from the Census, without a county, and once from USGS,
    with one. Left apart, a region lists the town twice and pays to search it twice.
    """
    by_name: dict[str, list[dict[str, Any]]] = {}
    for item in settlements:
        by_name.setdefault(_normalize_name(item["name"]), []).append(item)

    merged = []
    for group in by_name.values():
        kept: list[dict[str, Any]] = []
        for item in sorted(group, key=lambda item: PLACE_PRIORITY.get(item.get("place_status"), 3)):
            twin = next(
                (
                    other
                    for other in kept
                    if (not other.get("county") or not item.get("county") or other["county"] == item["county"])
                    and other.get("searchable", True) == item.get("searchable", True)
                    and _distance_km(other, item) <= SAME_PLACE_KM
                ),
                None,
            )
            if twin is None:
                kept.append(dict(item))
                continue
            twin["county"] = twin.get("county") or item.get("county")
            for key in ("sources", "source_types"):
                twin[key] = list(dict.fromkeys([*twin.get(key, []), *item.get(key, [])]))
        merged.extend(kept)
    return merged


def _load_checked_in_parts(payload: dict[str, Any]) -> dict[str, Any]:
    parts = payload.get("parts")
    if not parts:
        return payload

    settlements: list[dict[str, Any]] = []
    for relative_path in parts:
        part_path = DATA_PATH.parent / relative_path
        part_payload = json.loads(part_path.read_text(encoding="utf-8"))
        if isinstance(part_payload, list):
            settlements.extend(part_payload)
        else:
            settlements.extend(part_payload.get("settlements", []))
    payload["settlements"] = settlements
    return payload


@lru_cache(maxsize=1)
def _load_index() -> dict[str, Any]:
    if not DATA_PATH.exists():
        builder = DATA_PATH.parent.parent / "scripts" / "build_place_index.py"
        try:
            subprocess.run(
                [sys.executable, str(builder)],
                cwd=str(builder.parent.parent),
                check=True,
                timeout=180,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(
                "Settlement index is missing and could not be generated automatically."
            ) from exc
    if not DATA_PATH.exists():
        raise RuntimeError(f"Settlement index was not created at {DATA_PATH}.")
    payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    payload = _load_checked_in_parts(payload)
    payload["settlements"] = _merge_sources(payload.get("settlements", []))
    return payload


def _find_place(query: str, settlements: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve "Paris", "Paris, KY" or "Salem, Morgan" to one place, or say why that is not possible."""
    name, *extras = [part.strip() for part in query.split(",") if part.strip()] or [query]
    extras = [part for part in extras if part.casefold() not in {"ky", STATE_NAME.casefold()}]
    county = re.sub(r"\s+county$", "", extras[0], flags=re.IGNORECASE) if extras else None

    normalized = _normalize_name(name)
    matches = [item for item in settlements if _normalize_name(item["name"]) == normalized]
    if not matches:  # "Paris city" is how the Census writes Paris; "Cave City" is a name
        stripped = re.sub(r"\s+(city|town|village|borough|municipality|cdp)$", "", normalized)
        matches = [item for item in settlements if _normalize_name(item["name"]) == stripped]
    if county:
        matches = [item for item in matches if (item.get("county") or "").casefold() == county.casefold()]
    if not matches:
        raise ValueError(f"{query!r} was not found in the Kentucky settlement index.")

    best = min(PLACE_PRIORITY.get(item.get("place_status"), 3) for item in matches)
    matches = [item for item in matches if PLACE_PRIORITY.get(item.get("place_status"), 3) == best]
    if len(matches) > 1:
        counties = ", ".join(sorted({item.get("county") or "unknown" for item in matches}))
        raise ValueError(
            f'{query!r} is ambiguous: there is one in each of these counties: {counties}. '
            f'Write it as "{name}, <County>".'
        )
    return matches[0]


def needs_county(settlement: dict[str, Any]) -> bool:
    """True when the bare town name would mean another place, or several."""
    if not settlement.get("county"):
        return False
    searchable = [item for item in _load_index()["settlements"] if item.get("searchable", True)]
    try:
        return _find_place(settlement["name"], searchable).get("county") != settlement["county"]
    except ValueError:
        return True


def _resolve_anchor(query: str, settlements: list[dict[str, Any]]) -> AnchorLocation:
    match = _find_place(query, settlements)
    return AnchorLocation(
        query=query,
        display_name=f"{match['name']}, Kentucky",
        latitude=float(match["latitude"]),
        longitude=float(match["longitude"]),
    )


def _ordered_polygon(anchors: list[AnchorLocation]) -> list[tuple[float, float]]:
    """Walk the anchors around their middle, so the order they were typed in cannot cross the outline."""
    middle_lon = sum(anchor.longitude for anchor in anchors) / len(anchors)
    middle_lat = sum(anchor.latitude for anchor in anchors) / len(anchors)
    ordered = sorted(
        anchors,
        key=lambda anchor: math.atan2(anchor.latitude - middle_lat, anchor.longitude - middle_lon),
    )
    return [(anchor.longitude, anchor.latitude) for anchor in ordered]


def _point_in_polygon(
    longitude: float,
    latitude: float,
    polygon: list[tuple[float, float]],
) -> bool:
    inside = False
    previous = len(polygon) - 1
    for current in range(len(polygon)):
        current_lon, current_lat = polygon[current]
        previous_lon, previous_lat = polygon[previous]
        crosses_latitude = (current_lat > latitude) != (previous_lat > latitude)
        if crosses_latitude:
            intersection_lon = (
                (previous_lon - current_lon)
                * (latitude - current_lat)
                / (previous_lat - current_lat)
                + current_lon
            )
            if longitude < intersection_lon:
                inside = not inside
        previous = current
    return inside


def select_settlements(names: list[str]) -> list[Settlement]:
    searchable = [item for item in _load_index().get("settlements", []) if item.get("searchable", True)]
    selected: list[Settlement] = []
    problems: list[str] = []
    for requested in names:
        try:
            settlement = Settlement.model_validate(_find_place(requested, searchable))
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if settlement not in selected:
            selected.append(settlement)
    if problems:
        raise ValueError(" ".join(problems))
    return selected


async def expand_region(anchor_queries: list[str]) -> RegionExpansion:
    if len(anchor_queries) < 3:
        raise ValueError("A region requires at least three named anchor locations.")
    if len(anchor_queries) > 5:
        raise ValueError("Use no more than five anchor locations.")

    index = _load_index()
    indexed_settlements = [
        item for item in index.get("settlements", [])
        if item.get("searchable", True)
    ]
    anchors = [
        _resolve_anchor(query, indexed_settlements)
        for query in anchor_queries
    ]
    polygon = _ordered_polygon(anchors)
    corners = {(anchor.longitude, anchor.latitude) for anchor in anchors}

    settlements = [
        Settlement.model_validate(item)
        for item in indexed_settlements
        if (float(item["longitude"]), float(item["latitude"])) not in corners
        and _point_in_polygon(
            float(item["longitude"]), float(item["latitude"]),
            polygon,
        )
    ]
    settlements.sort(key=lambda item: item.name.casefold())

    warnings: list[str] = []
    if len(settlements) < 10:
        warnings.append(
            "The local gazetteer returned a small settlement set; inspect the "
            "anchors and polygon before launching business searches."
        )

    source_notes = [
        "Anchors and settlements were resolved from a locally generated Kentucky gazetteer index.",
        "The index combines USGS GNIS populated places with the 2025 U.S. Census Gazetteer.",
        "Historical GNIS places are retained in the source index but excluded from the searchable settlement queue.",
        "The anchor towns themselves are not included; the region is what lies between them.",
        "Settlement inclusion uses deterministic point-in-polygon filtering; no LLM or live map query is involved.",
    ]
    return RegionExpansion(
        state=STATE_NAME,
        dataset_generated_at=index.get("generated_at", "unknown"),
        anchors=anchors,
        settlements=settlements,
        warnings=warnings,
        source_notes=source_notes,
    )
