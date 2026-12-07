import json
import sqlite3
import threading
import logging
import time

import config
from .schema import SCHEMA_SQL

log = logging.getLogger(__name__)


def _parse_node_list(raw):
    """Parse affected_nodes from either JSON or Python repr format."""
    if not raw:
        return []
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        # Handle Python repr format: "['!abc', '!def']"
        import ast
        try:
            return ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            return []


class DataStore:
    _NODES_COLUMNS = frozenset({
        "short_name", "long_name", "hw_model", "latitude", "longitude",
        "altitude", "last_seen", "battery_level", "voltage", "channel_util",
        "air_util_tx", "uptime_seconds", "role", "is_airborne",
    })
    _DEAD_ZONES_COLUMNS = frozenset({
        "name", "center_lat", "center_lon", "area_km2", "cell_count",
        "avg_shadow_score", "max_shadow_score", "cause", "first_detected",
        "last_updated", "active",
    })
    _BLACK_HOLES_COLUMNS = frozenset({
        "name", "center_lat", "center_lon", "radius_km", "severity",
        "evidence_type", "affected_nodes", "description", "first_detected",
        "last_updated", "active", "notified",
    })
    _NODE_ROUTING_STATS_COLUMNS = frozenset({
        "packets_seen", "packets_as_relay", "avg_hops_taken", "expected_hops",
        "forwarding_ratio", "via_mqtt_pct", "asymmetric_links", "last_updated",
    })
    _WEATHER_COLUMNS = frozenset({
        "temperature_c", "humidity_pct", "pressure_hpa", "precipitation_mm",
        "cloud_cover_pct", "wind_speed_kmh", "wind_direction_deg",
    })

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = None

    def initialize(self):
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL is crash-safe (only the last commits can be lost on
        # power failure) and avoids an fsync on every MQTT packet commit.
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute("PRAGMA cache_size=-32000")  # ~32 MB page cache
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA_SQL)
        self._migrate()
        self._conn.commit()
        log.info("Database initialized at %s", self.db_path)

    def _migrate(self):
        """Add columns to tables that already existed before they were introduced.

        `CREATE TABLE IF NOT EXISTS` in SCHEMA_SQL is a no-op on a table that's
        already there, so new columns on existing tables need an explicit,
        idempotent ALTER TABLE here.
        """
        existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(nodes)")}
        if "is_airborne" not in existing:
            self._conn.execute("ALTER TABLE nodes ADD COLUMN is_airborne INTEGER NOT NULL DEFAULT 0")
            cur = self._conn.execute(
                "UPDATE nodes SET is_airborne = 1 WHERE altitude > ?", (config.AIRBORNE_ALTITUDE_M,))
            log.info("Migrated: added nodes.is_airborne, backfilled %d existing node(s) above %.0fm",
                      cur.rowcount, config.AIRBORNE_ALTITUDE_M)

        # dead_zone_cells is gone: zones are matched geographically now, and
        # numpy ints had been stored in it as BLOBs, so it grew without bound
        # (hundreds of millions of rows). On a huge legacy DB, run
        # tools/compact_db.py first: dropping it here would block startup.
        tables = {r["name"] for r in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "dead_zone_cells" in tables:
            log.info("Migrating: dropping obsolete dead_zone_cells table")
            self._conn.execute("DROP TABLE dead_zone_cells")

        # (pair, time) index serves the anomaly detector's per-pair lookups,
        # and node_b_id is needed for node purges (`node_b_id IN (...)`).
        self._conn.execute("DROP INDEX IF EXISTS idx_links_pair")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_links_pair_time "
            "ON link_observations(node_a_id, node_b_id, timestamp)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_links_node_b ON link_observations(node_b_id)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_grid_elev_null ON coverage_grid(grid_row, grid_col) "
            "WHERE elevation_m IS NULL")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_grid_shadow ON coverage_grid(shadow_score)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_anomaly_type_pair "
            "ON anomaly_events(event_type, node_a_id, node_b_id, timestamp)")

    def _execute(self, sql, params=()):
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _fetchall(self, sql, params=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def _fetchone(self, sql, params=()):
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    # --- Nodes ---

    def upsert_node(self, node_id: str, **kwargs):
        unknown = set(kwargs) - self._NODES_COLUMNS
        if unknown:
            log.warning("upsert_node: ignoring unknown columns: %s", unknown)
            kwargs = {k: v for k, v in kwargs.items() if k in self._NODES_COLUMNS}
        if kwargs.get("last_seen") is None:
            kwargs["last_seen"] = int(time.time())
        # Only non-None values are written, on insert and on update alike, so a
        # partial packet never blanks out fields learned from an earlier one.
        fields = {k: v for k, v in kwargs.items() if v is not None}
        cols = ", ".join(["node_id"] + list(fields))
        placeholders = ", ".join(["?"] * (len(fields) + 1))
        updates = ", ".join(f"{k} = excluded.{k}" for k in fields)
        self._execute(
            f"INSERT INTO nodes ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT(node_id) DO UPDATE SET {updates}",
            [node_id] + list(fields.values()),
        )

    def get_node(self, node_id: str):
        return self._fetchone("SELECT * FROM nodes WHERE node_id = ?", (node_id,))

    def get_all_nodes(self):
        return self._fetchall("SELECT * FROM nodes ORDER BY last_seen DESC")

    def get_active_nodes(self, hours: int = None):
        h = hours if hours is not None else config.NODE_ACTIVE_HOURS
        cutoff = int(time.time()) - (h * 3600)
        return self._fetchall("SELECT * FROM nodes WHERE last_seen > ? ORDER BY last_seen DESC", (cutoff,))

    def get_node_position(self, node_id: str):
        node = self._fetchone("SELECT latitude, longitude FROM nodes WHERE node_id = ? AND latitude IS NOT NULL", (node_id,))
        if node:
            return (node["latitude"], node["longitude"])
        return None

    # --- Positions ---

    def insert_position(self, node_id: str, ts: int, lat: float, lon: float, alt: float = None, sats: int = None):
        self._execute(
            "INSERT INTO positions (node_id, timestamp, latitude, longitude, altitude, sats_in_view) VALUES (?, ?, ?, ?, ?, ?)",
            (node_id, ts, lat, lon, alt, sats),
        )
        self.upsert_node(node_id, latitude=lat, longitude=lon, altitude=alt, last_seen=ts)

    def get_node_positions(self, node_id: str, hours: int = 24):
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            "SELECT * FROM positions WHERE node_id = ? AND timestamp > ? ORDER BY timestamp", (node_id, cutoff)
        )

    # --- Link Observations ---

    def insert_link_observation(self, ts: int, node_a: str, node_b: str,
                                 a_lat: float = None, a_lon: float = None,
                                 b_lat: float = None, b_lon: float = None,
                                 snr: float = None, rssi: float = None,
                                 distance: float = None, weather_id: int = None):
        self._execute(
            """INSERT INTO link_observations
               (timestamp, node_a_id, node_b_id, node_a_lat, node_a_lon, node_b_lat, node_b_lon,
                snr, rssi, distance_km, weather_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts, node_a, node_b, a_lat, a_lon, b_lat, b_lon, snr, rssi, distance, weather_id),
        )

    def get_link_observations(self, start_ts: int = None, end_ts: int = None,
                               node_a: str = None, node_b: str = None, limit: int = 10000):
        sql = "SELECT * FROM link_observations WHERE 1=1"
        params = []
        if start_ts:
            sql += " AND timestamp >= ?"
            params.append(start_ts)
        if end_ts:
            sql += " AND timestamp <= ?"
            params.append(end_ts)
        if node_a:
            sql += " AND (node_a_id = ? OR node_b_id = ?)"
            params.extend([node_a, node_a])
        if node_b:
            sql += " AND (node_a_id = ? OR node_b_id = ?)"
            params.extend([node_b, node_b])
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        return self._fetchall(sql, params)

    def get_latest_links(self, hours: int = 24):
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            """SELECT node_a_id, node_b_id,
                      AVG(snr) as avg_snr, MIN(snr) as min_snr, MAX(snr) as max_snr,
                      AVG(rssi) as avg_rssi,
                      AVG(distance_km) as avg_distance,
                      COUNT(*) as obs_count,
                      MAX(timestamp) as last_seen,
                      node_a_lat, node_a_lon, node_b_lat, node_b_lon
               FROM link_observations
               WHERE timestamp > ?
               GROUP BY node_a_id, node_b_id
               ORDER BY obs_count DESC""",
            (cutoff,),
        )

    def get_node_snr_stats(self, node_id: str, hours: int):
        """Aggregate SNR across every link this node appears in (either side), over a window."""
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchone(
            """SELECT AVG(snr) as avg_snr, COUNT(*) as obs_count
               FROM link_observations
               WHERE (node_a_id = ? OR node_b_id = ?) AND timestamp > ? AND snr IS NOT NULL""",
            (node_id, node_id, cutoff),
        )

    def get_link_stats(self, node_a: str, node_b: str):
        return self._fetchone(
            """SELECT AVG(snr) as avg_snr, MIN(snr) as min_snr, MAX(snr) as max_snr,
                      AVG(rssi) as avg_rssi, COUNT(*) as obs_count,
                      AVG(distance_km) as avg_distance,
                      MIN(timestamp) as first_seen, MAX(timestamp) as last_seen
               FROM link_observations
               WHERE (node_a_id = ? AND node_b_id = ?) OR (node_a_id = ? AND node_b_id = ?)""",
            (node_a, node_b, node_b, node_a),
        )

    # --- Weather ---

    def insert_weather(self, ts: int, lat: float, lon: float, **conditions) -> int:
        unknown = set(conditions) - self._WEATHER_COLUMNS
        if unknown:
            log.warning("insert_weather: ignoring unknown columns: %s", unknown)
            conditions = {k: v for k, v in conditions.items() if k in self._WEATHER_COLUMNS}
        cols = ["timestamp", "latitude", "longitude"] + list(conditions.keys())
        placeholders = ", ".join(["?"] * len(cols))
        vals = [ts, lat, lon] + list(conditions.values())
        cur = self._execute(
            f"INSERT INTO weather_observations ({', '.join(cols)}) VALUES ({placeholders})", vals
        )
        return cur.lastrowid

    def get_latest_weather(self):
        return self._fetchone("SELECT * FROM weather_observations ORDER BY timestamp DESC LIMIT 1")

    def get_weather_near_time(self, ts: int):
        row = self._fetchone(
            "SELECT id FROM weather_observations ORDER BY ABS(timestamp - ?) LIMIT 1", (ts,)
        )
        return row["id"] if row else None

    # --- Device Metrics ---

    def insert_device_metrics(self, node_id: str, ts: int, battery: int = None,
                               voltage: float = None, ch_util: float = None,
                               air_util: float = None, uptime: int = None):
        self._execute(
            "INSERT INTO device_metrics (node_id, timestamp, battery_level, voltage, channel_util, air_util_tx, uptime_seconds) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (node_id, ts, battery, voltage, ch_util, air_util, uptime),
        )
        self.upsert_node(node_id, battery_level=battery, voltage=voltage,
                         channel_util=ch_util, air_util_tx=air_util, uptime_seconds=uptime, last_seen=ts)

    def get_node_metrics_history(self, node_id: str, hours: int = 24):
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            "SELECT * FROM device_metrics WHERE node_id = ? AND timestamp > ? ORDER BY timestamp",
            (node_id, cutoff),
        )

    # --- Anomalies ---

    def insert_anomaly(self, ts: int, event_type: str, desc: str, node_a: str = None, node_b: str = None):
        self._execute(
            "INSERT INTO anomaly_events (timestamp, event_type, description, node_a_id, node_b_id) VALUES (?, ?, ?, ?, ?)",
            (ts, event_type, desc, node_a, node_b),
        )

    def recent_anomaly_exists(self, event_type: str, node_a: str, node_b: str, since_ts: int) -> bool:
        return self._fetchone(
            """SELECT 1 FROM anomaly_events
               WHERE event_type = ? AND node_a_id IS ? AND node_b_id IS ? AND timestamp > ?
               LIMIT 1""",
            (event_type, node_a, node_b, since_ts),
        ) is not None

    def get_pending_anomalies(self):
        return self._fetchall("SELECT * FROM anomaly_events WHERE notified = 0 ORDER BY timestamp")

    def mark_anomaly_notified(self, anomaly_id: int):
        self._execute("UPDATE anomaly_events SET notified = 1 WHERE id = ?", (anomaly_id,))

    # --- Summary ---

    def get_ledger_stats(self):
        """Aggregate stats for the nepamesh.com Node Ledger dashboard."""
        now = int(time.time())
        h1 = now - 3600
        h24 = now - 86400
        d14 = now - 14 * 86400
        d30 = now - 30 * 86400

        nodes_online = self._fetchone("SELECT COUNT(*) as c FROM nodes WHERE last_seen > ?", (h1,))["c"]
        alerts_24h = self._fetchone(
            "SELECT COUNT(*) as c FROM anomaly_events WHERE timestamp > ?", (h24,)
        )["c"]

        # Uptime: fraction of the last 24 hourly buckets with at least one packet observed.
        hourly = self._fetchall(
            """SELECT CAST((timestamp - ?) / 3600 AS INTEGER) as bucket
               FROM packet_observations WHERE timestamp > ? GROUP BY bucket""",
            (h24, h24),
        )
        uptime_pct = round(min(len(hourly), 24) / 24 * 100, 1)

        # Nodes-online trend: hourly coverage_snapshots over the last 30 days.
        snapshots = self._fetchall(
            "SELECT active_nodes FROM coverage_snapshots WHERE timestamp > ? ORDER BY timestamp", (d30,)
        )
        nodes_trend = [s["active_nodes"] for s in snapshots][-30:]

        # Uptime trend: which of the last 30 days had any packet activity at all.
        daily = self._fetchall(
            """SELECT CAST((timestamp - ?) / 86400 AS INTEGER) as day
               FROM packet_observations WHERE timestamp > ? GROUP BY day""",
            (d30, d30),
        )
        days_with_data = {d["day"] for d in daily}
        uptime_trend = [100.0 if d in days_with_data else 0.0 for d in range(30)]

        # Alerts trend: daily anomaly counts over the last 14 days.
        alerts_daily = self._fetchall(
            """SELECT CAST((timestamp - ?) / 86400 AS INTEGER) as day, COUNT(*) as c
               FROM anomaly_events WHERE timestamp > ? GROUP BY day""",
            (d14, d14),
        )
        alerts_by_day = {d["day"]: d["c"] for d in alerts_daily}
        alerts_trend = [alerts_by_day.get(d, 0) for d in range(14)]

        return {
            "generated_at": now,
            "nodes_online": nodes_online,
            "alerts_24h": alerts_24h,
            "uptime_pct": uptime_pct,
            "nodes_trend": nodes_trend,
            "uptime_trend": uptime_trend,
            "alerts_trend": alerts_trend,
        }

    def get_mesh_summary(self):
        now = int(time.time())
        h1 = now - 3600
        h_active = now - (config.NODE_ACTIVE_HOURS * 3600)
        return {
            "total_nodes": self._fetchone("SELECT COUNT(*) as c FROM nodes")["c"],
            "active_nodes_1h": self._fetchone("SELECT COUNT(*) as c FROM nodes WHERE last_seen > ?", (h1,))["c"],
            "active_nodes": self._fetchone("SELECT COUNT(*) as c FROM nodes WHERE last_seen > ?", (h_active,))["c"],
            "total_links": self._fetchone("SELECT COUNT(*) as c FROM link_observations WHERE timestamp > ?", (h_active,))["c"],
            "unique_pairs": self._fetchone(
                "SELECT COUNT(DISTINCT node_a_id || '-' || node_b_id) as c FROM link_observations WHERE timestamp > ?", (h_active,)
            )["c"],
            "total_positions": self._fetchone("SELECT COUNT(*) as c FROM positions")["c"],
            "latest_weather": self.get_latest_weather(),
        }

    def get_links_with_weather(self, hours: int = 168):
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            """SELECT l.*, w.temperature_c, w.humidity_pct, w.pressure_hpa,
                      w.cloud_cover_pct, w.wind_speed_kmh, w.precipitation_mm
               FROM link_observations l
               LEFT JOIN weather_observations w ON l.weather_id = w.id
               WHERE l.timestamp > ? AND l.weather_id IS NOT NULL
               ORDER BY l.timestamp""",
            (cutoff,),
        )

    # --- Shadow Mapper: Nodes with Positions ---

    def get_nodes_with_positions(self, max_age_hours: int = None, include_airborne: bool = False):
        """Positioned nodes seen within the active window (default config.NODE_ACTIVE_HOURS).

        Pass max_age_hours=0 to include every positioned node regardless of age.
        Excludes nodes flagged `is_airborne` (aircraft-mounted or transient
        high-altitude contacts) unless include_airborne=True — this is the
        node source for coverage/shadow-grid recalculation and the shadow
        map, so a plane passing overhead shouldn't skew ground coverage.
        """
        airborne_clause = "" if include_airborne else "AND is_airborne = 0 "
        hours = max_age_hours if max_age_hours is not None else config.NODE_ACTIVE_HOURS
        if hours and hours > 0:
            cutoff = int(time.time()) - (hours * 3600)
            return self._fetchall(
                "SELECT * FROM nodes WHERE latitude IS NOT NULL AND longitude IS NOT NULL "
                f"{airborne_clause}AND last_seen > ? ORDER BY last_seen DESC",
                (cutoff,),
            )
        return self._fetchall(
            f"SELECT * FROM nodes WHERE latitude IS NOT NULL AND longitude IS NOT NULL {airborne_clause}"
            "ORDER BY last_seen DESC"
        )

    def get_link_counts_by_node(self, hours: int = 24) -> dict:
        """`{node_id: observation_count}` over the window, counting either side of a link."""
        cutoff = int(time.time()) - (hours * 3600)
        rows = self._fetchall(
            """SELECT node_id, SUM(c) AS c FROM (
                   SELECT node_a_id AS node_id, COUNT(*) AS c FROM link_observations
                   WHERE timestamp > ? GROUP BY node_a_id
                   UNION ALL
                   SELECT node_b_id AS node_id, COUNT(*) AS c FROM link_observations
                   WHERE timestamp > ? AND node_b_id != node_a_id GROUP BY node_b_id
               ) GROUP BY node_id""",
            (cutoff, cutoff),
        )
        return {r["node_id"]: r["c"] for r in rows}

    def get_link_count_for_node(self, node_id: str, hours: int = 24):
        cutoff = int(time.time()) - (hours * 3600)
        row = self._fetchone(
            "SELECT COUNT(*) as c FROM link_observations WHERE (node_a_id = ? OR node_b_id = ?) AND timestamp > ?",
            (node_id, node_id, cutoff),
        )
        return row["c"] if row else 0

    # --- Shadow Mapper: Elevation Cache ---

    def _executemany(self, sql, params_list):
        with self._lock:
            cur = self._conn.executemany(sql, params_list)
            self._conn.commit()
            return cur

    def cache_elevation(self, lat: float, lon: float, elevation_m: float):
        self._execute(
            "INSERT OR REPLACE INTO elevation_cache (latitude, longitude, elevation_m, fetched_at) VALUES (?, ?, ?, ?)",
            (round(lat, 5), round(lon, 5), elevation_m, int(time.time())),
        )

    def cache_elevations_bulk(self, data: list):
        self._executemany(
            "INSERT OR REPLACE INTO elevation_cache (latitude, longitude, elevation_m, fetched_at) VALUES (?, ?, ?, ?)",
            [(round(lat, 5), round(lon, 5), elev, int(time.time())) for lat, lon, elev in data],
        )

    def get_cached_elevation(self, lat: float, lon: float):
        row = self._fetchone(
            "SELECT elevation_m FROM elevation_cache WHERE ROUND(latitude, 5) = ? AND ROUND(longitude, 5) = ?",
            (round(lat, 5), round(lon, 5)),
        )
        return row["elevation_m"] if row else None

    def get_cached_elevations_bulk(self, coords: list):
        results = {}
        for lat, lon in coords:
            elev = self.get_cached_elevation(lat, lon)
            if elev is not None:
                results[(round(lat, 5), round(lon, 5))] = elev
        return results

    # --- Shadow Mapper: Coverage Grid ---

    def replace_grid(self, cells):
        """Swap in a whole new grid in one transaction.

        `cells` is an iterable of (row, col, lat, lon, coverage, shadow,
        obs_density, reachable, last_updated). Old cells are deleted first,
        so a grid that shrinks leaves no stale rows behind. Elevation is
        then filled from elevation_cache wherever a cell center was looked
        up before.
        """
        with self._lock:
            try:
                self._conn.execute("DELETE FROM coverage_grid")
                self._conn.executemany(
                    """INSERT INTO coverage_grid
                       (grid_row, grid_col, center_lat, center_lon, coverage_score, shadow_score,
                        obs_density, reachable_nodes, obstructed_nodes, last_updated)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                    cells,
                )
                self._conn.execute(
                    """UPDATE coverage_grid SET elevation_m = (
                           SELECT ec.elevation_m FROM elevation_cache ec
                           WHERE ROUND(ec.latitude, 5) = ROUND(coverage_grid.center_lat, 5)
                             AND ROUND(ec.longitude, 5) = ROUND(coverage_grid.center_lon, 5))
                       WHERE elevation_m IS NULL""")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def update_grid_scores(self, scores):
        """Update scores in place for an unchanged grid, keeping elevation.

        `scores` is an iterable of (coverage, shadow, obs_density, reachable,
        last_updated, row, col).
        """
        with self._lock:
            try:
                self._conn.executemany(
                    """UPDATE coverage_grid SET coverage_score = ?, shadow_score = ?,
                       obs_density = ?, reachable_nodes = ?, last_updated = ?
                       WHERE grid_row = ? AND grid_col = ?""",
                    scores,
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def get_grid_cells_missing_elevation(self, limit: int = 500):
        return self._fetchall(
            "SELECT grid_row, grid_col, center_lat, center_lon FROM coverage_grid "
            "WHERE elevation_m IS NULL LIMIT ?", (limit,))

    def set_grid_elevations(self, rows: list):
        """`rows` is a list of (elevation_m, grid_row, grid_col)."""
        self._executemany(
            "UPDATE coverage_grid SET elevation_m = ? WHERE grid_row = ? AND grid_col = ?", rows)

    def get_grid_cells(self):
        return self._fetchall("SELECT * FROM coverage_grid ORDER BY grid_row, grid_col")

    def get_grid_shadow_scores(self):
        """Memory-efficient: return only (row, col, shadow_score, lat, lon) tuples."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT grid_row, grid_col, shadow_score, center_lat, center_lon FROM coverage_grid"
            ).fetchall()
            return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    def get_shadow_cells(self, threshold: float = 0.6):
        return self._fetchall(
            "SELECT center_lat, center_lon, shadow_score, elevation_m FROM coverage_grid "
            "WHERE shadow_score >= ? ORDER BY shadow_score DESC",
            (threshold,),
        )

    # --- Shadow Mapper: Dead Zones ---

    def insert_dead_zone(self, name: str, center_lat: float, center_lon: float,
                          area_km2: float, cell_count: int, avg_shadow: float,
                          max_shadow: float, cause: str = None):
        now = int(time.time())
        cur = self._execute(
            """INSERT INTO dead_zones (name, center_lat, center_lon, area_km2, cell_count,
               avg_shadow_score, max_shadow_score, cause, first_detected, last_updated, active)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (name, center_lat, center_lon, area_km2, cell_count, avg_shadow, max_shadow, cause, now, now),
        )
        return cur.lastrowid

    def update_dead_zone(self, zone_id: int, **kwargs):
        unknown = set(kwargs) - self._DEAD_ZONES_COLUMNS
        if unknown:
            log.warning("update_dead_zone: ignoring unknown columns: %s", unknown)
            kwargs = {k: v for k, v in kwargs.items() if k in self._DEAD_ZONES_COLUMNS}
        kwargs["last_updated"] = int(time.time())
        sets = [f"{k} = ?" for k in kwargs]
        vals = list(kwargs.values()) + [zone_id]
        self._execute(f"UPDATE dead_zones SET {', '.join(sets)} WHERE id = ?", vals)

    def deactivate_dead_zone(self, zone_id: int):
        self._execute("UPDATE dead_zones SET active = 0, last_updated = ? WHERE id = ?",
                       (int(time.time()), zone_id))

    def get_dead_zones(self, active_only: bool = True):
        if active_only:
            return self._fetchall("SELECT * FROM dead_zones WHERE active = 1 ORDER BY area_km2 DESC")
        return self._fetchall("SELECT * FROM dead_zones ORDER BY active DESC, area_km2 DESC")

    def get_dead_zone(self, zone_id: int):
        return self._fetchone("SELECT * FROM dead_zones WHERE id = ?", (zone_id,))

    def get_dead_zone_by_name(self, name: str):
        return self._fetchone("SELECT * FROM dead_zones WHERE LOWER(name) LIKE ?",
                               (f"%{name.lower()}%",))

    def prune_inactive_dead_zones(self, max_age_hours: int):
        """Delete dead zones that have been inactive for longer than the window."""
        cutoff = int(time.time()) - (max_age_hours * 3600)
        cur = self._execute(
            "DELETE FROM dead_zones WHERE active = 0 AND last_updated < ?", (cutoff,))
        return cur.rowcount

    # --- Shadow Mapper: Placement Suggestions ---

    def clear_placement_suggestions(self):
        self._execute("DELETE FROM placement_suggestions")

    def insert_placement_suggestions(self, suggestions: list):
        self._executemany(
            """INSERT INTO placement_suggestions
               (latitude, longitude, elevation_m, shadow_reduction_km2,
                shadow_reduction_pct, cells_improved, rank, reasoning, computed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            suggestions,
        )

    def get_placement_suggestions(self, limit: int = 5):
        return self._fetchall(
            "SELECT * FROM placement_suggestions ORDER BY rank LIMIT ?", (limit,)
        )

    # --- Shadow Mapper: Coverage Snapshots ---

    def insert_coverage_snapshot(self, total_cells: int, covered: int, shadow: int,
                                  coverage_pct: float, total_area: float, covered_area: float,
                                  shadow_area: float, active_nodes: int, dead_zone_count: int):
        self._execute(
            """INSERT INTO coverage_snapshots
               (timestamp, total_cells, covered_cells, shadow_cells, coverage_pct,
                total_area_km2, covered_area_km2, shadow_area_km2, active_nodes, dead_zone_count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (int(time.time()), total_cells, covered, shadow, coverage_pct,
             total_area, covered_area, shadow_area, active_nodes, dead_zone_count),
        )

    def get_coverage_snapshots(self, days: int = 30):
        cutoff = int(time.time()) - (days * 86400)
        return self._fetchall(
            "SELECT * FROM coverage_snapshots WHERE timestamp > ? ORDER BY timestamp", (cutoff,)
        )

    def get_latest_snapshot(self):
        return self._fetchone("SELECT * FROM coverage_snapshots ORDER BY timestamp DESC LIMIT 1")

    # --- Shadow Mapper: Grid Metadata ---

    def save_grid_metadata(self, min_lat, max_lat, min_lon, max_lon, cell_size, rows, cols):
        now = int(time.time())
        existing = self._fetchone("SELECT * FROM grid_metadata WHERE id = 1")
        if existing:
            self._execute(
                """UPDATE grid_metadata SET min_lat=?, max_lat=?, min_lon=?, max_lon=?,
                   cell_size_m=?, rows=?, cols=?, updated_at=? WHERE id=1""",
                (min_lat, max_lat, min_lon, max_lon, cell_size, rows, cols, now),
            )
        else:
            self._execute(
                """INSERT INTO grid_metadata (id, min_lat, max_lat, min_lon, max_lon,
                   cell_size_m, rows, cols, created_at, updated_at)
                   VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (min_lat, max_lat, min_lon, max_lon, cell_size, rows, cols, now, now),
            )

    def get_grid_metadata(self):
        return self._fetchone("SELECT * FROM grid_metadata WHERE id = 1")

    # --- Shadow Mapper: Coverage Summary ---

    def get_coverage_summary(self):
        now = int(time.time())
        h24 = now - (config.NODE_ACTIVE_HOURS * 3600)
        total = self._fetchone("SELECT COUNT(*) as c FROM coverage_grid")
        shadow = self._fetchone("SELECT COUNT(*) as c FROM coverage_grid WHERE shadow_score >= 0.6")
        zones = self._fetchone("SELECT COUNT(*) as c FROM dead_zones WHERE active = 1")
        nodes = self._fetchone("SELECT COUNT(*) as c FROM nodes WHERE last_seen > ?", (h24,))
        meta = self.get_grid_metadata()
        cell_area_km2 = (meta["cell_size_m"] / 1000.0) ** 2 if meta else 0.01
        total_c = total["c"] if total else 0
        shadow_c = shadow["c"] if shadow else 0
        covered_c = total_c - shadow_c
        return {
            "total_cells": total_c,
            "covered_cells": covered_c,
            "shadow_cells": shadow_c,
            "coverage_pct": round((covered_c / total_c * 100) if total_c > 0 else 0, 1),
            "total_area_km2": round(total_c * cell_area_km2, 2),
            "covered_area_km2": round(covered_c * cell_area_km2, 2),
            "shadow_area_km2": round(shadow_c * cell_area_km2, 2),
            "dead_zone_count": zones["c"] if zones else 0,
            "active_nodes": nodes["c"] if nodes else 0,
        }

    # --- Black Hole Detection: Packet Observations ---

    def insert_packet_observation(self, timestamp, packet_id, from_id, to_id,
                                   portnum, hop_start, hop_limit, rx_snr, rx_rssi,
                                   via_mqtt, relay_node, channel):
        hops_taken = None
        if hop_start is not None and hop_limit is not None and hop_start > 0:
            hops_taken = hop_start - hop_limit
        self._execute(
            """INSERT INTO packet_observations
               (timestamp, packet_id, from_id, to_id, portnum, hop_start, hop_limit,
                hops_taken, rx_snr, rx_rssi, via_mqtt, relay_node, channel)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (timestamp, packet_id, from_id, to_id, portnum, hop_start, hop_limit,
             hops_taken, rx_snr, rx_rssi, 1 if via_mqtt else 0, relay_node, channel),
        )

    def get_packet_stats_by_node(self, hours=24):
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            """SELECT from_id,
                      COUNT(*) as packet_count,
                      AVG(hops_taken) as avg_hops,
                      MAX(hops_taken) as max_hops,
                      SUM(CASE WHEN via_mqtt = 1 THEN 1 ELSE 0 END) as mqtt_count,
                      AVG(rx_snr) as avg_snr,
                      AVG(rx_rssi) as avg_rssi
               FROM packet_observations
               WHERE timestamp > ? AND hops_taken IS NOT NULL
               GROUP BY from_id
               ORDER BY packet_count DESC""",
            (cutoff,),
        )

    def get_relay_stats(self, hours=24):
        """Get nodes that appear as relay_node and how often."""
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            """SELECT relay_node as node_id,
                      COUNT(*) as relay_count
               FROM packet_observations
               WHERE timestamp > ? AND relay_node IS NOT NULL
               GROUP BY relay_node
               ORDER BY relay_count DESC""",
            (cutoff,),
        )

    # --- Black Hole Detection: Traceroutes ---

    def insert_traceroute(self, timestamp, origin_id, destination_id,
                           route_forward, snr_forward, route_back, snr_back,
                           hop_count, completed):
        self._execute(
            """INSERT INTO traceroutes
               (timestamp, origin_id, destination_id, route_forward, snr_forward,
                route_back, snr_back, hop_count, completed)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (timestamp, origin_id, destination_id,
             json.dumps(route_forward) if route_forward else None,
             json.dumps(snr_forward) if snr_forward else None,
             json.dumps(route_back) if route_back else None,
             json.dumps(snr_back) if snr_back else None,
             hop_count, 1 if completed else 0),
        )

    def get_traceroutes(self, hours=24, limit=50):
        cutoff = int(time.time()) - (hours * 3600)
        rows = self._fetchall(
            """SELECT * FROM traceroutes
               WHERE timestamp > ?
               ORDER BY timestamp DESC LIMIT ?""",
            (cutoff, limit),
        )
        for r in rows:
            if r.get("route_forward"):
                r["route_forward"] = json.loads(r["route_forward"])
            if r.get("snr_forward"):
                r["snr_forward"] = json.loads(r["snr_forward"])
            if r.get("route_back"):
                r["route_back"] = json.loads(r["route_back"])
            if r.get("snr_back"):
                r["snr_back"] = json.loads(r["snr_back"])
        return rows

    # --- Black Hole Detection: Asymmetric Links ---

    def get_asymmetric_links(self, hours=24, min_obs=3):
        """Find links where A sees B but B never sees A (or vice versa)."""
        cutoff = int(time.time()) - (hours * 3600)
        return self._fetchall(
            """SELECT a.node_a_id, a.node_b_id,
                      a.cnt as forward_obs,
                      COALESCE(b.cnt, 0) as reverse_obs,
                      a.avg_snr as forward_snr,
                      a.avg_dist as distance_km
               FROM (
                   SELECT node_a_id, node_b_id, COUNT(*) as cnt,
                          AVG(snr) as avg_snr, AVG(distance_km) as avg_dist
                   FROM link_observations
                   WHERE timestamp > ?
                   GROUP BY node_a_id, node_b_id
                   HAVING cnt >= ?
               ) a
               LEFT JOIN (
                   SELECT node_a_id, node_b_id, COUNT(*) as cnt
                   FROM link_observations
                   WHERE timestamp > ?
                   GROUP BY node_a_id, node_b_id
               ) b ON a.node_a_id = b.node_b_id AND a.node_b_id = b.node_a_id
               WHERE COALESCE(b.cnt, 0) = 0
               ORDER BY a.cnt DESC""",
            (cutoff, min_obs, cutoff),
        )

    # --- Black Hole Detection: Black Holes ---

    def insert_black_hole(self, name, center_lat, center_lon, radius_km,
                           severity, evidence_type, affected_nodes, description):
        now = int(time.time())
        cur = self._execute(
            """INSERT INTO black_holes
               (name, center_lat, center_lon, radius_km, severity, evidence_type,
                affected_nodes, description, first_detected, last_updated, active)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (name, center_lat, center_lon, radius_km, severity, evidence_type,
             json.dumps(affected_nodes) if affected_nodes else None,
             description, now, now),
        )
        return cur.lastrowid

    def update_black_hole(self, bh_id, **kwargs):
        unknown = set(kwargs) - self._BLACK_HOLES_COLUMNS
        if unknown:
            log.warning("update_black_hole: ignoring unknown columns: %s", unknown)
            kwargs = {k: v for k, v in kwargs.items() if k in self._BLACK_HOLES_COLUMNS}
        kwargs["last_updated"] = int(time.time())
        sets = [f"{k} = ?" for k in kwargs]
        vals = list(kwargs.values()) + [bh_id]
        self._execute(f"UPDATE black_holes SET {', '.join(sets)} WHERE id = ?", vals)

    def get_black_holes(self, active_only=True):
        if active_only:
            rows = self._fetchall(
                "SELECT * FROM black_holes WHERE active = 1 ORDER BY severity DESC")
        else:
            rows = self._fetchall(
                "SELECT * FROM black_holes ORDER BY active DESC, severity DESC")
        for r in rows:
            if r.get("affected_nodes"):
                r["affected_nodes"] = _parse_node_list(r["affected_nodes"])
        return rows

    def get_black_hole_by_name(self, name):
        row = self._fetchone(
            "SELECT * FROM black_holes WHERE LOWER(name) LIKE ?",
            (f"%{name.lower()}%",))
        if row and row.get("affected_nodes"):
            row["affected_nodes"] = _parse_node_list(row["affected_nodes"])
        return row

    def deactivate_black_hole(self, bh_id):
        self._execute(
            "UPDATE black_holes SET active = 0, last_updated = ? WHERE id = ?",
            (int(time.time()), bh_id))

    def get_unnotified_black_holes(self):
        rows = self._fetchall(
            "SELECT * FROM black_holes WHERE notified = 0 AND active = 1 ORDER BY severity DESC")
        for r in rows:
            if r.get("affected_nodes"):
                r["affected_nodes"] = _parse_node_list(r["affected_nodes"])
        return rows

    def mark_black_hole_notified(self, bh_id):
        self._execute("UPDATE black_holes SET notified = 1 WHERE id = ?", (bh_id,))

    # --- Black Hole Detection: Node Routing Stats ---

    def upsert_node_routing_stats(self, node_id, **kwargs):
        unknown = set(kwargs) - self._NODE_ROUTING_STATS_COLUMNS
        if unknown:
            log.warning("upsert_node_routing_stats: ignoring unknown columns: %s", unknown)
            kwargs = {k: v for k, v in kwargs.items() if k in self._NODE_ROUTING_STATS_COLUMNS}
        kwargs["last_updated"] = int(time.time())
        existing = self._fetchone(
            "SELECT * FROM node_routing_stats WHERE node_id = ?", (node_id,))
        if existing:
            sets = [f"{k} = ?" for k in kwargs]
            vals = list(kwargs.values()) + [node_id]
            self._execute(
                f"UPDATE node_routing_stats SET {', '.join(sets)} WHERE node_id = ?", vals)
        else:
            cols = ["node_id"] + list(kwargs.keys())
            placeholders = ", ".join(["?"] * len(cols))
            vals = [node_id] + list(kwargs.values())
            self._execute(
                f"INSERT INTO node_routing_stats ({', '.join(cols)}) VALUES ({placeholders})",
                vals)

    def get_node_routing_stats(self, node_id=None):
        if node_id:
            return self._fetchone(
                """SELECT nrs.*, n.short_name, n.long_name, n.role
                   FROM node_routing_stats nrs
                   LEFT JOIN nodes n ON nrs.node_id = n.node_id
                   WHERE nrs.node_id = ?""", (node_id,))
        return self._fetchall(
            """SELECT nrs.*, n.short_name, n.long_name, n.role
               FROM node_routing_stats nrs
               LEFT JOIN nodes n ON nrs.node_id = n.node_id
               ORDER BY nrs.forwarding_ratio ASC NULLS LAST""")

    def get_suspect_nodes(self, max_forwarding_ratio=0.1, min_packets=10):
        """Nodes with low forwarding ratio relative to their position in the mesh."""
        return self._fetchall(
            """SELECT nrs.*, n.short_name, n.long_name, n.latitude, n.longitude
               FROM node_routing_stats nrs
               JOIN nodes n ON nrs.node_id = n.node_id
               WHERE nrs.forwarding_ratio IS NOT NULL
               AND nrs.forwarding_ratio <= ?
               AND nrs.packets_seen >= ?
               AND n.latitude IS NOT NULL
               ORDER BY nrs.forwarding_ratio ASC""",
            (max_forwarding_ratio, min_packets),
        )

    def cleanup_old_packets(self, max_age_hours=72):
        """Prune old packet observations to prevent DB bloat."""
        cutoff = int(time.time()) - (max_age_hours * 3600)
        self._execute("DELETE FROM packet_observations WHERE timestamp < ?", (cutoff,))

    def _queue_purge_notices(self, node_ids: list, reason: str):
        """Queue a DM notice for anyone who claimed a node about to be purged.

        Must be called (within the caller's lock) before the node_claims rows
        for these node_ids are deleted, since it reads them.
        """
        if not node_ids:
            return
        now = int(time.time())
        placeholders = ", ".join("?" * len(node_ids))
        claims = self._conn.execute(
            f"""SELECT nc.discord_user_id, nc.node_id, n.short_name, n.long_name
                FROM node_claims nc LEFT JOIN nodes n ON nc.node_id = n.node_id
                WHERE nc.node_id IN ({placeholders})""",
            node_ids,
        ).fetchall()
        for c in claims:
            label = c["short_name"] or c["long_name"] or c["node_id"]
            self._conn.execute(
                """INSERT INTO claim_purge_notices
                   (discord_user_id, node_id, label, reason, purged_at, notified)
                   VALUES (?, ?, ?, ?, ?, 0)""",
                (c["discord_user_id"], c["node_id"], label, reason, now),
            )

    def cleanup_old_nodes(self, max_age_hours=24):
        """Trim stale nodes not seen within max_age_hours (see config.STALE_NODE_DAYS).

        Deletes dependent rows first — nodes.node_id is referenced by FK from
        several tables, so a bare DELETE FROM nodes throws IntegrityError as
        soon as any of them still has rows for a stale node (same shape as
        cleanup_out_of_region).
        """
        cutoff = int(time.time()) - (max_age_hours * 3600)
        stale = "SELECT node_id FROM nodes WHERE last_seen < ?"
        with self._lock:
            stale_ids = [r["node_id"] for r in
                         self._conn.execute("SELECT node_id FROM nodes WHERE last_seen < ?", (cutoff,))]
            self._queue_purge_notices(stale_ids, reason=f"not seen in over {max_age_hours // 24} days")
            self._conn.execute("PRAGMA foreign_keys=OFF")
            self._conn.execute(f"DELETE FROM positions WHERE node_id IN ({stale})", (cutoff,))
            self._conn.execute(f"DELETE FROM device_metrics WHERE node_id IN ({stale})", (cutoff,))
            self._conn.execute(f"DELETE FROM packet_observations WHERE from_id IN ({stale})", (cutoff,))
            self._conn.execute(
                f"DELETE FROM traceroutes WHERE origin_id IN ({stale}) OR destination_id IN ({stale})",
                (cutoff, cutoff))
            self._conn.execute(
                f"DELETE FROM link_observations WHERE node_a_id IN ({stale}) OR node_b_id IN ({stale})",
                (cutoff, cutoff))
            self._conn.execute(f"DELETE FROM node_routing_stats WHERE node_id IN ({stale})", (cutoff,))
            self._conn.execute(f"DELETE FROM node_claims WHERE node_id IN ({stale})", (cutoff,))
            self._conn.execute("DELETE FROM nodes WHERE last_seen < ?", (cutoff,))
            self._conn.commit()
            self._conn.execute("PRAGMA foreign_keys=ON")

    def cleanup_old_timeseries(self, max_age_hours=168):
        """Prune all time-series tables to the given retention window."""
        cutoff = int(time.time()) - (max_age_hours * 3600)
        self._execute("DELETE FROM link_observations WHERE timestamp < ?", (cutoff,))
        self._execute("DELETE FROM positions WHERE timestamp < ?", (cutoff,))
        self._execute("DELETE FROM device_metrics WHERE timestamp < ?", (cutoff,))
        self._execute("DELETE FROM weather_observations WHERE timestamp < ?", (cutoff,))
        self._execute("DELETE FROM traceroutes WHERE timestamp < ?", (cutoff,))

    def cleanup_old_anomalies(self, max_age_days=30):
        """Keep the alert history bounded; notified events past the window are dropped."""
        cutoff = int(time.time()) - (max_age_days * 86400)
        self._execute("DELETE FROM anomaly_events WHERE notified = 1 AND timestamp < ?", (cutoff,))

    def optimize(self):
        """Hourly housekeeping: return freed pages to the OS, refresh planner stats,
        and keep the WAL from growing."""
        with self._lock:
            if self._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:  # INCREMENTAL
                self._conn.execute("PRAGMA incremental_vacuum")
            self._conn.execute("PRAGMA optimize")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def cleanup_out_of_region(self, center_lat: float, center_lon: float, radius_km: float):
        """Delete nodes outside the service area along with all their dependent rows."""
        import math
        nodes = self._fetchall(
            "SELECT node_id, latitude, longitude FROM nodes WHERE latitude IS NOT NULL AND longitude IS NOT NULL"
        )
        out_of_region = []
        for n in nodes:
            dlat = math.radians(n["latitude"] - center_lat)
            dlon = math.radians(n["longitude"] - center_lon)
            a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(center_lat)) * math.cos(math.radians(n["latitude"])) * math.sin(dlon / 2) ** 2
            dist = 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
            if dist > radius_km:
                out_of_region.append(n["node_id"])
        if not out_of_region:
            return 0
        with self._lock:
            self._queue_purge_notices(out_of_region, reason="outside the service region")
            self._conn.execute("PRAGMA foreign_keys=OFF")
            for nid in out_of_region:
                self._conn.execute("DELETE FROM positions WHERE node_id = ?", (nid,))
                self._conn.execute("DELETE FROM device_metrics WHERE node_id = ?", (nid,))
                self._conn.execute("DELETE FROM packet_observations WHERE from_id = ?", (nid,))
                self._conn.execute("DELETE FROM traceroutes WHERE origin_id = ? OR destination_id = ?", (nid, nid))
                self._conn.execute("DELETE FROM link_observations WHERE node_a_id = ? OR node_b_id = ?", (nid, nid))
                self._conn.execute("DELETE FROM node_routing_stats WHERE node_id = ?", (nid,))
                self._conn.execute("DELETE FROM node_claims WHERE node_id = ?", (nid,))
                self._conn.execute("DELETE FROM nodes WHERE node_id = ?", (nid,))
            self._conn.commit()
            self._conn.execute("PRAGMA foreign_keys=ON")
        return len(out_of_region)

    # --- Router health ---

    ROUTER_ROLES = ("ROUTER", "ROUTER_CLIENT", "ROUTER_LATE")

    def get_router_nodes(self):
        """All nodes whose last known role is a routing role."""
        placeholders = ", ".join("?" * len(self.ROUTER_ROLES))
        return self._fetchall(
            f"SELECT * FROM nodes WHERE role IN ({placeholders}) ORDER BY last_seen ASC",
            self.ROUTER_ROLES,
        )

    # --- Node claims ---

    def claim_node(self, discord_user_id: str, node_id: str):
        self._execute(
            """INSERT INTO node_claims (discord_user_id, node_id, claimed_at, notified_offline)
               VALUES (?, ?, ?, 0)
               ON CONFLICT(discord_user_id, node_id) DO NOTHING""",
            (discord_user_id, node_id, int(time.time())),
        )

    def unclaim_node(self, discord_user_id: str, node_id: str):
        cur = self._execute(
            "DELETE FROM node_claims WHERE discord_user_id = ? AND node_id = ?",
            (discord_user_id, node_id),
        )
        return cur.rowcount > 0

    def get_claims_for_user(self, discord_user_id: str):
        return self._fetchall(
            """SELECT nc.*, n.short_name, n.long_name, n.last_seen, n.role
               FROM node_claims nc
               LEFT JOIN nodes n ON nc.node_id = n.node_id
               WHERE nc.discord_user_id = ?
               ORDER BY nc.claimed_at DESC""",
            (discord_user_id,),
        )

    def get_claim(self, discord_user_id: str, node_id: str):
        return self._fetchone(
            "SELECT * FROM node_claims WHERE discord_user_id = ? AND node_id = ?",
            (discord_user_id, node_id),
        )

    def get_claims_for_node(self, node_id: str):
        """Every discord_user_id that has claimed a given node."""
        return self._fetchall(
            "SELECT discord_user_id FROM node_claims WHERE node_id = ?",
            (node_id,),
        )

    def get_all_claims(self):
        """All claims joined with current node state, for the offline-DM sweep."""
        return self._fetchall(
            """SELECT nc.*, n.short_name, n.long_name, n.last_seen
               FROM node_claims nc
               LEFT JOIN nodes n ON nc.node_id = n.node_id"""
        )

    def set_claim_notified(self, discord_user_id: str, node_id: str, notified: bool):
        self._execute(
            "UPDATE node_claims SET notified_offline = ? WHERE discord_user_id = ? AND node_id = ?",
            (1 if notified else 0, discord_user_id, node_id),
        )

    def get_unnotified_purge_notices(self):
        return self._fetchall("SELECT * FROM claim_purge_notices WHERE notified = 0")

    def mark_purge_notice_notified(self, notice_id: int):
        self._execute("UPDATE claim_purge_notices SET notified = 1 WHERE id = ?", (notice_id,))

