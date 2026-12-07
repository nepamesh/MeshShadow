"""Dead-zone (shadow region) detection and lifecycle management.

A "dead zone" is a contiguous region of grid cells whose shadow score exceeds
`SHADOW_THRESHOLD`. Detection uses `scipy.ndimage.label` to find 4-connected
components on the boolean mask, filters out blobs smaller than `min_cells`,
and emits one zone record per surviving component.

`update_dead_zones` is the upsert path: it matches each newly detected zone
to the nearest active zone whose center lies within a radius of either zone
(geographic matching, so it survives the grid being rebuilt with shifted
row/col indices), updating it in place. Existing zones with no match are
deactivated rather than deleted; hourly maintenance prunes old inactive ones.

Zone names follow the pattern "<compass-dir> Shadow (<distance>mi)" relative
to the mesh center, with " #2", " #3" suffixes for collisions.
"""

import logging
import math
import time

import gc
import numpy as np
from scipy import ndimage

from database.store import DataStore

log = logging.getLogger(__name__)


def _direction_from_center(lat, lon, center_lat, center_lon):
    """Return one of N/NE/E/SE/S/SW/W/NW for the bearing from center to (lat, lon)."""
    dlat = lat - center_lat
    dlon = lon - center_lon
    angle = math.degrees(math.atan2(dlon, dlat))
    if angle < 0:
        angle += 360

    directions = [
        (0, "N"), (45, "NE"), (90, "E"), (135, "SE"),
        (180, "S"), (225, "SW"), (270, "W"), (315, "NW"), (360, "N"),
    ]
    for i in range(len(directions) - 1):
        mid = (directions[i][0] + directions[i + 1][0]) / 2
        if angle < mid:
            return directions[i][1]
    return "N"


def _distance_km(lat1, lon1, lat2, lon2):
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def name_dead_zone(center_lat, center_lon, mesh_center_lat, mesh_center_lon, existing_names):
    """Generate a human-friendly zone name like 'NE Shadow (3.2mi)'.

    Adds ' #2', ' #3', ... if the base name already exists in `existing_names`
    (case-insensitive) so persisted names stay unique within the active set.
    """
    direction = _direction_from_center(center_lat, center_lon, mesh_center_lat, mesh_center_lon)
    distance = _distance_km(center_lat, center_lon, mesh_center_lat, mesh_center_lon)

    distance_mi = distance * 0.621371
    base_name = f"{direction} Shadow ({distance_mi:.1f}mi)"

    name = base_name
    counter = 2
    while name.lower() in [n.lower() for n in existing_names]:
        name = f"{base_name} #{counter}"
        counter += 1

    return name


def detect_dead_zones(store: DataStore, shadow_threshold: float, min_cells: int):
    """Find connected dead-zone blobs on the current shadow grid.

    Returns a list of dicts (`cell_count`, `area_km2`, `center_lat/lon`,
    `avg_shadow`, `max_shadow`) sorted by area descending. Pure read — does
    not write to the database; `update_dead_zones` handles persistence.
    """
    grid_meta = store.get_grid_metadata()
    if not grid_meta:
        return []

    rows = grid_meta["rows"]
    cols = grid_meta["cols"]

    # Memory-efficient: only fetch the columns we need, not full rows
    shadow_data = store.get_grid_shadow_scores()
    if not shadow_data:
        return []

    arr = np.asarray(shadow_data, dtype=np.float64)
    del shadow_data
    r_idx = arr[:, 0].astype(np.int64)
    c_idx = arr[:, 1].astype(np.int64)
    ok = (r_idx >= 0) & (r_idx < rows) & (c_idx >= 0) & (c_idx < cols)
    r_idx, c_idx, arr = r_idx[ok], c_idx[ok], arr[ok]

    shadow_grid = np.zeros((rows, cols), dtype=np.float32)
    lat_grid = np.zeros((rows, cols), dtype=np.float64)
    lon_grid = np.zeros((rows, cols), dtype=np.float64)
    shadow_grid[r_idx, c_idx] = arr[:, 2]
    lat_grid[r_idx, c_idx] = arr[:, 3]
    lon_grid[r_idx, c_idx] = arr[:, 4]
    del arr, r_idx, c_idx

    is_shadow = shadow_grid >= shadow_threshold
    labeled, num_features = ndimage.label(is_shadow)

    cell_area_km2 = (grid_meta["cell_size_m"] / 1000.0) ** 2
    zones = []

    if num_features:
        # Per-label statistics in one pass each, instead of a full-grid mask per label.
        flat_labels = labeled.ravel()
        n = num_features + 1
        counts = np.bincount(flat_labels, minlength=n)
        shadow_sum = np.bincount(flat_labels, weights=shadow_grid.ravel(), minlength=n)
        has_pos = (lat_grid.ravel() != 0)
        pos_counts = np.bincount(flat_labels, weights=has_pos, minlength=n)
        lat_sum = np.bincount(flat_labels, weights=lat_grid.ravel(), minlength=n)
        lon_sum = np.bincount(flat_labels, weights=lon_grid.ravel(), minlength=n)
        max_shadow = ndimage.maximum(shadow_grid, labeled, index=np.arange(1, n))

        for zone_label in range(1, n):
            count = int(counts[zone_label])
            if count < min_cells or pos_counts[zone_label] == 0:
                continue
            zones.append({
                "cell_count": count,
                "area_km2": count * cell_area_km2,
                "center_lat": float(lat_sum[zone_label] / pos_counts[zone_label]),
                "center_lon": float(lon_sum[zone_label] / pos_counts[zone_label]),
                "avg_shadow": float(shadow_sum[zone_label] / count),
                "max_shadow": float(max_shadow[zone_label - 1]),
            })

    del shadow_grid, lat_grid, lon_grid, labeled
    gc.collect()

    zones.sort(key=lambda z: z["area_km2"], reverse=True)
    log.info("Detected %d dead zones (from %d connected components, threshold=%.2f)",
             len(zones), num_features, shadow_threshold)
    return zones


def _zone_radius_km(area_km2: float) -> float:
    return math.sqrt(max(area_km2, 0.0) / math.pi)


def _match_score(new_zone, existing_zone):
    """Distance between centers if the zones plausibly are the same region, else None.

    Same region = the centers are within the larger of the two zones' equivalent
    radii, and the areas are within 4x of each other.
    """
    dist = _distance_km(new_zone["center_lat"], new_zone["center_lon"],
                        existing_zone["center_lat"], existing_zone["center_lon"])
    reach = max(_zone_radius_km(new_zone["area_km2"]), _zone_radius_km(existing_zone["area_km2"]))
    a, b = new_zone["area_km2"], existing_zone["area_km2"]
    if dist > reach or min(a, b) <= 0 or max(a, b) / min(a, b) > 4:
        return None
    return dist


def update_dead_zones(store: DataStore, shadow_threshold: float, min_cells: int,
                       mesh_center_lat: float, mesh_center_lon: float):
    """Reconcile freshly detected zones with the stored active ones.

    Each new zone is matched to the closest unmatched active zone that covers
    the same region (see `_match_score`) and updated in place, which keeps its
    id and name. Otherwise a new zone is inserted with a generated name.
    Active zones with no match are deactivated.
    """
    new_zones = detect_dead_zones(store, shadow_threshold, min_cells)
    existing = store.get_dead_zones(active_only=True)

    matched_existing = set()
    existing_names = [e["name"] for e in existing]

    for nz in new_zones:
        best_match = None
        best_dist = None
        for ez in existing:
            if ez["id"] in matched_existing:
                continue
            dist = _match_score(nz, ez)
            if dist is not None and (best_dist is None or dist < best_dist):
                best_dist = dist
                best_match = ez

        if best_match:
            matched_existing.add(best_match["id"])
            store.update_dead_zone(
                best_match["id"],
                center_lat=nz["center_lat"],
                center_lon=nz["center_lon"],
                area_km2=nz["area_km2"],
                cell_count=nz["cell_count"],
                avg_shadow_score=nz["avg_shadow"],
                max_shadow_score=nz["max_shadow"],
                active=1,
            )
            log.debug("Updated dead zone '%s' (%d cells)", best_match["name"], nz["cell_count"])
        else:
            zone_name = name_dead_zone(nz["center_lat"], nz["center_lon"],
                                        mesh_center_lat, mesh_center_lon, existing_names)
            store.insert_dead_zone(
                zone_name, nz["center_lat"], nz["center_lon"],
                nz["area_km2"], nz["cell_count"], nz["avg_shadow"], nz["max_shadow"],
            )
            existing_names.append(zone_name)
            log.info("New dead zone: '%s' (%.2f km2, %d cells)", zone_name, nz["area_km2"], nz["cell_count"])

    for ez in existing:
        if ez["id"] not in matched_existing:
            store.deactivate_dead_zone(ez["id"])
            log.info("Deactivated dead zone: '%s'", ez["name"])
