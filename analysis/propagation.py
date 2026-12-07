"""SNR-based RF propagation anomaly detection.

For each node-pair with at least `min_observations` historical SNR samples,
compute the historical mean and stddev of SNR and compare the recent (last
hour) mean against it. Deviations beyond `snr_stddev_threshold` σ are
classified as 'ducting' (unusually high — possible atmospheric enhancement)
or 'fade' (unusually low — possible interference / weather attenuation).

Also detects 'lost_link' (a previously active pair has had no observations
in the last hour while both nodes are otherwise active) and 'new_link' (a
freshly observed long-range link, >10 km, with no prior history). Anomalies
are written to the `anomalies` table and picked up by the Discord alert
dispatcher.
"""

import logging
import math
import time

import config
from database.store import DataStore

log = logging.getLogger(__name__)


def haversine(lat1, lon1, lat2, lon2):
    """Great-circle distance between two lat/lon points (km)."""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def detect_anomalies(store: DataStore, snr_stddev_threshold: float = 2.0,
                     min_observations: int = 20, lost_link_hours: int = 6):
    """Run a single anomaly-detection pass and insert findings into the DB.

    Called periodically by the anomaly-detector thread in `main.py`. Each
    (event type, pair) is inserted at most once per `lost_link_hours`.
    """
    now = int(time.time())
    h1 = now - 3600
    # One alert per pair and event type per cooldown window. Without this the
    # same fade/ducting/lost link is re-inserted (and re-posted) every pass.
    cooldown_since = now - lost_link_hours * 3600

    def insert_once(event_type, desc, node_a, node_b):
        if store.recent_anomaly_exists(event_type, node_a, node_b, cooldown_since):
            return False
        store.insert_anomaly(now, event_type, desc, node_a, node_b)
        return True

    # Mean and variance per pair in a single aggregate pass (population
    # variance = E[x^2] - E[x]^2), rather than re-reading every pair's samples.
    pairs = store._fetchall(
        """SELECT node_a_id, node_b_id,
                  AVG(snr) AS mean_snr,
                  AVG(snr * snr) AS mean_sq_snr,
                  COUNT(*) AS total_obs,
                  SUM(CASE WHEN timestamp > ? THEN 1 ELSE 0 END) AS recent_obs,
                  AVG(CASE WHEN timestamp > ? THEN snr END) AS recent_mean_snr
           FROM link_observations
           WHERE snr IS NOT NULL
           GROUP BY node_a_id, node_b_id
           HAVING total_obs >= ?""",
        (h1, h1, min_observations),
    )
    last_seen = {n["node_id"]: n["last_seen"] for n in store.get_active_nodes(hours=1)}

    for pair in pairs:
        node_a = pair["node_a_id"]
        node_b = pair["node_b_id"]

        mean = pair["mean_snr"]
        variance = max(0.0, pair["mean_sq_snr"] - mean * mean)
        stddev = math.sqrt(variance)
        if stddev < 1e-9:
            continue

        recent_mean = pair["recent_mean_snr"]
        if recent_mean is None:
            # No recent observations: lost link, if both nodes are still active
            if pair["recent_obs"] == 0 and node_a in last_seen and node_b in last_seen:
                insert_once(
                    "lost_link",
                    f"Link {node_a} <-> {node_b} has had no observations in the last hour, "
                    f"but both nodes are active. Historical avg SNR: {mean:.1f} dB",
                    node_a, node_b,
                )
            continue

        deviation = (recent_mean - mean) / stddev

        if deviation > snr_stddev_threshold:
            if insert_once(
                "ducting",
                f"Link {node_a} <-> {node_b} SNR is unusually HIGH: "
                f"{recent_mean:.1f} dB (historical mean: {mean:.1f} dB, +{deviation:.1f}σ). "
                f"Possible atmospheric ducting or enhanced propagation.",
                node_a, node_b,
            ):
                log.info("Anomaly: ducting on %s <-> %s (%.1fσ)", node_a, node_b, deviation)

        elif deviation < -snr_stddev_threshold:
            if insert_once(
                "fade",
                f"Link {node_a} <-> {node_b} SNR is unusually LOW: "
                f"{recent_mean:.1f} dB (historical mean: {mean:.1f} dB, {deviation:.1f}σ). "
                f"Possible interference or atmospheric fade.",
                node_a, node_b,
            ):
                log.info("Anomaly: fade on %s <-> %s (%.1fσ)", node_a, node_b, deviation)

    # New long-range links: one row per pair (latest observation), using the
    # (node_a_id, node_b_id, timestamp) index for the history check.
    new_links = store._fetchall(
        """SELECT lo.node_a_id, lo.node_b_id, lo.snr, lo.distance_km, MAX(lo.timestamp) AS timestamp
           FROM link_observations lo
           WHERE lo.timestamp > ? AND lo.distance_km > 10
           AND NOT EXISTS (
               SELECT 1 FROM link_observations lo2
               WHERE lo2.node_a_id = lo.node_a_id
               AND lo2.node_b_id = lo.node_b_id
               AND lo2.timestamp <= ?
           )
           GROUP BY lo.node_a_id, lo.node_b_id""",
        (h1, h1),
    )
    for link in new_links:
        snr = f"{link['snr']:.1f} dB" if link["snr"] is not None else "n/a"
        insert_once(
            "new_link",
            f"New long-range link detected: {link['node_a_id']} <-> {link['node_b_id']} "
            f"at {link['distance_km']:.1f} km, SNR: {snr}",
            link["node_a_id"], link["node_b_id"],
        )

    log.debug("Anomaly detection completed, checked %d pairs", len(pairs))

    # Channel utilization alerts
    _check_channel_util(store, now)


def _check_channel_util(store: DataStore, now: int):
    """Alert when a node's average channel utilization over the last hour exceeds threshold.

    Uses a per-node cooldown so the same node isn't re-alerted until it either
    clears and re-crosses the threshold or the cooldown window expires.
    """
    threshold = config.CHANNEL_UTIL_THRESHOLD
    cooldown_sec = config.CHANNEL_UTIL_ALERT_COOLDOWN_HOURS * 3600
    since = now - 3600

    rows = store._fetchall(
        """SELECT node_id, AVG(channel_util) AS avg_util, MAX(channel_util) AS max_util
           FROM device_metrics
           WHERE timestamp > ? AND channel_util IS NOT NULL
           GROUP BY node_id
           HAVING avg_util >= ?""",
        (since, threshold),
    )

    for row in rows:
        node_id = row["node_id"]
        avg_util = row["avg_util"]
        max_util = row["max_util"]

        # Skip if already alerted within the cooldown window
        recent = store._fetchone(
            """SELECT id FROM anomaly_events
               WHERE event_type = 'chan_util_high' AND node_a_id = ?
               AND timestamp > ?""",
            (node_id, now - cooldown_sec),
        )
        if recent:
            continue

        node = store.get_node(node_id)
        label = (node.get("short_name") or node.get("long_name") or node_id) if node else node_id
        store.insert_anomaly(
            now, "chan_util_high",
            f"Node {label} ({node_id}) channel utilization is high: "
            f"avg {avg_util:.1f}% (peak {max_util:.1f}%) over the last hour "
            f"(threshold: {threshold:.0f}%). "
            f"Heavy traffic or congestion may be degrading mesh performance.",
            node_id,
        )
        log.info("Anomaly: chan_util_high on %s (avg %.1f%%)", node_id, avg_util)
