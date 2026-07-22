"""
PMM Service — VictoriaMetrics integration.

Confirmed from your PMM environment:
  - Metrics endpoint: /victoriametrics/api/v1/query (and /query_range)
  - Server label:     node_name  (e.g. "AcefoneUkhopper", "AcefoneUkmainDB1")
  - MySQL metrics:    mysql_global_status_*, mysql_slave_status_*
  - OS metrics:       node_cpu_seconds_total, node_memory_*, node_filesystem_*

PMM node_name → DBA tool server mapping:
  Each Server row has an optional pmm_node_name field. When set, the
  dashboard fetches live metrics for that server from PMM. When blank,
  PMM data is skipped and the server shows only inventory data.

  Example mapping:
    DBA tool name: "mysql-slave-08"  →  pmm_node_name: "AcefoneUkhopper"
    DBA tool name: "mongo-prod-01"   →  pmm_node_name: "AcefoneUkmongoDB2"

Configuration (.env):
  PMM_URL        = https://pmm-server.therealpbx.co.in
  PMM_API_KEY    = eyJrIjoi...
  PMM_VERIFY_SSL = false
"""

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

_cache: dict[str, tuple[float, Any]] = {}
CACHE_TTL = 60   # seconds


def _cached(key: str, fn):
    now = time.monotonic()
    if key in _cache:
        ts, val = _cache[key]
        if now - ts < CACHE_TTL:
            return val
    val = fn()
    _cache[key] = (now, val)
    return val


class PMMService:
    def __init__(self, base_url: str, api_key: str, verify_ssl: bool = False):
        self.base_url = base_url.rstrip("/")
        self.api_key  = api_key
        self.verify   = verify_ssl
        self._sess    = None

    def _session(self):
        if self._sess is None:
            import requests
            s = requests.Session()
            s.headers["Authorization"] = f"Bearer {self.api_key}"
            s.verify = self.verify
            # Suppress SSL warnings when verify=False
            if not self.verify:
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            self._sess = s
        return self._sess

    # ── PromQL helpers ────────────────────────────────────────────────

    def _q(self, promql: str, timeout: int = 8) -> list[dict]:
        """Instant query. Returns list of {metric:{labels}, value:[ts,val]}."""
        url = self.base_url + "/victoriametrics/api/v1/query"
        try:
            r = self._session().get(url, params={"query": promql}, timeout=timeout)
            r.raise_for_status()
            d = r.json()
            if d.get("status") == "success":
                return d.get("data", {}).get("result", [])
        except Exception as exc:  # noqa: BLE001
            logger.debug("PMM instant query failed [%s]: %s", promql[:60], exc)
        return []

    def _qr(self, promql: str, hours: int = 24, step: str = "3600") -> list[dict]:
        """Range query. Returns list of {metric:{labels}, values:[[ts,val]...]}."""
        import time as _t
        end   = int(_t.time())
        start = end - hours * 3600
        url = self.base_url + "/victoriametrics/api/v1/query_range"
        try:
            r = self._session().get(url, params={
                "query": promql, "start": start, "end": end, "step": step,
            }, timeout=15)
            r.raise_for_status()
            d = r.json()
            if d.get("status") == "success":
                return d.get("data", {}).get("result", [])
        except Exception as exc:  # noqa: BLE001
            logger.debug("PMM range query failed [%s]: %s", promql[:60], exc)
        return []

    @staticmethod
    def _val(results: list, node_name: str | None = None, default: float = 0.0) -> float:
        """Extract single float from instant query results."""
        for r in results:
            if node_name and r["metric"].get("node_name") != node_name:
                continue
            try:
                return round(float(r["value"][1]), 2)
            except Exception:  # noqa: BLE001
                pass
        return default

    @staticmethod
    def _series(results: list) -> list[tuple[int, float]]:
        """Extract [(ts, value)] from range query results."""
        if not results:
            return []
        out = []
        for ts, v in results[0].get("values", []):
            try:
                out.append((int(ts), round(float(v), 2)))
            except Exception:  # noqa: BLE001
                pass
        return out

    # ── Connectivity ──────────────────────────────────────────────────

    def is_reachable(self) -> bool:
        try:
            return len(self._q("up", timeout=5)) > 0
        except Exception:  # noqa: BLE001
            return False

    # ── Per-node instant metrics ──────────────────────────────────────

    def get_node_metrics(self) -> dict[str, dict]:
        """
        Returns dict keyed by node_name with CPU/memory/disk/uptime.
        Example: {"AcefoneUkhopper": {"cpu_pct": 45.2, "memory_pct": 62.1, ...}}
        """
        def _fetch():
            # CPU: percentage busy (100 - idle%)
            # Use avg over 5m, group by node_name
            cpu_r = self._q(
                'avg by (node_name) '
                '(100 - (avg by (node_name, cpu) '
                '(rate(node_cpu_seconds_total{mode="idle"}[5m]))) * 100)'
            )
            # Memory: used %
            mem_used_r = self._q(
                'avg by (node_name) '
                '(node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes)'
                ' / node_memory_MemTotal_bytes * 100'
            )
            # Disk: used % on root filesystem — exclude tmpfs/overlay mounts
            disk_r = self._q(
                'avg by (node_name) ('
                '(node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"}'
                ' - node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"})'
                ' / node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"}'
                ') * 100'
            )
            # Disk free GB
            disk_free_r = self._q(
                'avg by (node_name) '
                '(node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"})'
                ' / 1073741824'
            )
            # Uptime seconds
            uptime_r = self._q(
                'avg by (node_name) (node_time_seconds - node_boot_time_seconds)'
            )

            nodes: dict[str, dict] = {}

            for r in cpu_r:
                n = r["metric"].get("node_name", "")
                if n:
                    nodes.setdefault(n, {"node_name": n})
                    try:
                        nodes[n]["cpu_pct"] = round(float(r["value"][1]), 1)
                    except Exception: pass  # noqa: BLE001

            for r in mem_used_r:
                n = r["metric"].get("node_name", "")
                if n:
                    nodes.setdefault(n, {"node_name": n})
                    try:
                        nodes[n]["memory_pct"] = round(float(r["value"][1]), 1)
                    except Exception: pass  # noqa: BLE001

            for r in disk_r:
                n = r["metric"].get("node_name", "")
                if n:
                    nodes.setdefault(n, {"node_name": n})
                    try:
                        nodes[n]["disk_pct"] = round(float(r["value"][1]), 1)
                    except Exception: pass  # noqa: BLE001

            for r in disk_free_r:
                n = r["metric"].get("node_name", "")
                if n:
                    nodes.setdefault(n, {"node_name": n})
                    try:
                        nodes[n]["disk_free_gb"] = round(float(r["value"][1]), 1)
                    except Exception: pass  # noqa: BLE001

            for r in uptime_r:
                n = r["metric"].get("node_name", "")
                if n:
                    nodes.setdefault(n, {"node_name": n})
                    try:
                        nodes[n]["uptime_sec"] = int(float(r["value"][1]))
                    except Exception: pass  # noqa: BLE001

            return nodes

        return _cached("node_metrics", _fetch)

    def get_node_metrics_for(self, node_name: str) -> dict:
        """Get metrics for a single node_name."""
        all_nodes = self.get_node_metrics()
        return all_nodes.get(node_name, {})

    # ── Summary metrics (dashboard KPI row) ──────────────────────────

    def get_summary_metrics(self) -> dict:
        """Aggregate metrics across all nodes for dashboard risk KPI row."""
        def _fetch():
            # MySQL connection saturation — worst server
            conn_pct_r = self._q(
                'max by (node_name) '
                '(mysql_global_status_threads_connected '
                '/ mysql_global_variables_max_connections * 100)'
            )
            max_conn_pct = 0.0
            max_conn_node = ""
            for r in conn_pct_r:
                try:
                    v = float(r["value"][1])
                    if v > max_conn_pct:
                        max_conn_pct = v
                        max_conn_node = r["metric"].get("node_name", "")
                except Exception: pass  # noqa: BLE001

            # Replica lag — worst replica
            lag_r = self._q("mysql_slave_status_seconds_behind_master")
            max_lag = 0
            max_lag_node = ""
            for r in lag_r:
                try:
                    v = int(float(r["value"][1]))
                    if v > max_lag:
                        max_lag = v
                        max_lag_node = r["metric"].get("node_name", "")
                except Exception: pass  # noqa: BLE001

            # Slow queries per hour (rate × 3600)
            sq_r = self._q(
                "sum(rate(mysql_global_status_slow_queries[1h])) * 3600"
            )
            slow_queries_per_hr = round(self._val(sq_r))

            # MySQL deadlocks per hour
            dl_r = self._q(
                "sum(rate("
                "mysql_info_schema_innodb_metrics_lock_lock_deadlocks_total"
                "[1h])) * 3600"
            )
            deadlocks_per_hr = round(self._val(dl_r))

            # Avg CPU/memory across all nodes
            cpu_r  = self._q(
                '100 - avg(rate(node_cpu_seconds_total{mode="idle"}[5m]) * 100)'
            )
            mem_r  = self._q(
                'avg(node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes)'
                ' / avg(node_memory_MemTotal_bytes) * 100'
            )
            return {
                "max_connection_pct":  round(max_conn_pct, 1),
                "max_conn_node":       max_conn_node,
                "max_replica_lag_sec": max_lag,
                "max_lag_node":        max_lag_node,
                "slow_queries_per_hr": slow_queries_per_hr,
                "deadlocks_per_hr":    deadlocks_per_hr,
                "avg_cpu_pct":         round(self._val(cpu_r), 1),
                "avg_memory_pct":      round(self._val(mem_r), 1),
            }

        return _cached("summary_metrics", _fetch)

    # ── Connection saturation per server ─────────────────────────────

    def get_connection_saturation(self) -> list[dict]:
        """Per-server MySQL connection %, sorted worst first."""
        def _fetch():
            pct_r  = self._q(
                'mysql_global_status_threads_connected '
                '/ mysql_global_variables_max_connections * 100'
            )
            curr_r = self._q("mysql_global_status_threads_connected")
            max_r  = self._q("mysql_global_variables_max_connections")

            curr_m = {r["metric"].get("node_name", ""): r["value"][1] for r in curr_r}
            max_m  = {r["metric"].get("node_name", ""): r["value"][1] for r in max_r}

            out = []
            seen = set()
            for r in pct_r:
                n = r["metric"].get("node_name", "")
                if not n or n in seen:
                    continue
                seen.add(n)
                try:
                    out.append({
                        "node_name":       n,
                        "connection_pct":  round(float(r["value"][1]), 1),
                        "current":         int(float(curr_m.get(n, 0))),
                        "max_connections": int(float(max_m.get(n, 0))),
                    })
                except Exception: pass  # noqa: BLE001

            out.sort(key=lambda x: x["connection_pct"], reverse=True)
            return out[:10]

        return _cached("conn_saturation", _fetch)

    # ── Replica lag per server ────────────────────────────────────────

    def get_replica_lags(self) -> list[dict]:
        """Per-replica lag seconds, sorted worst first."""
        def _fetch():
            r = self._q("mysql_slave_status_seconds_behind_master")
            out = []
            for item in r:
                n = item["metric"].get("node_name", item["metric"].get("instance", ""))
                try:
                    lag = int(float(item["value"][1]))
                    if lag >= 0:
                        out.append({"node_name": n, "lag_sec": lag})
                except Exception: pass  # noqa: BLE001
            out.sort(key=lambda x: x["lag_sec"], reverse=True)
            return out

        return _cached("replica_lags", _fetch)

    # ── Storage per node ──────────────────────────────────────────────

    def get_storage_per_node(self) -> list[dict]:
        """Per-node disk used %, sorted highest first."""
        def _fetch():
            used_r = self._q(
                '(node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"}'
                ' - node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"})'
                ' / node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"}'
                ' * 100'
            )
            free_r = self._q(
                'node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"}'
                ' / 1073741824'
            )
            free_m = {r["metric"].get("node_name", ""): float(r["value"][1]) for r in free_r}

            out = []
            seen = set()
            for r in used_r:
                n = r["metric"].get("node_name", "")
                if not n or n in seen:
                    continue
                seen.add(n)
                try:
                    pct = round(float(r["value"][1]), 1)
                    out.append({
                        "node_name": n,
                        "used_pct":  pct,
                        "free_gb":   round(free_m.get(n, 0), 1),
                    })
                except Exception: pass  # noqa: BLE001

            out.sort(key=lambda x: x["used_pct"], reverse=True)
            return out[:10]

        return _cached("storage_per_node", _fetch)

    # ── Time-series for sparkline charts ─────────────────────────────

    def get_timeseries(self, hours: int = 24) -> dict:
        """24h series for dashboard sparklines. step=3600 → 24 data points."""
        def _fetch():
            return {
                "cpu": self._series(self._qr(
                    '100 - avg(rate(node_cpu_seconds_total{mode="idle"}[5m]) * 100)',
                    hours=hours,
                )),
                "memory": self._series(self._qr(
                    'avg(node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes)'
                    ' / avg(node_memory_MemTotal_bytes) * 100',
                    hours=hours,
                )),
                "disk": self._series(self._qr(
                    '(avg(node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"})'
                    ' - avg(node_filesystem_avail_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"}))'
                    ' / avg(node_filesystem_size_bytes{mountpoint="/",fstype!~"tmpfs|overlay|devtmpfs"})'
                    ' * 100',
                    hours=hours,
                )),
                "connections": self._series(self._qr(
                    "sum(mysql_global_status_threads_connected)", hours=hours,
                )),
                "slow_queries": self._series(self._qr(
                    "sum(rate(mysql_global_status_slow_queries[5m])) * 300",
                    hours=hours,
                )),
            }

        return _cached(f"timeseries_{hours}h", _fetch)

    # ── All nodes list (for the mapping UI) ──────────────────────────

    def get_all_node_names(self) -> list[str]:
        """
        Return ALL unique node_name values PMM currently monitors.
        Uses the label values API which covers every metric and every node
        regardless of whether it is currently up or down.
        """
        def _fetch():
            # Union of service_name (DB instances) and node_name (hosts).
            # service_name is the correct identifier for MySQL/MongoDB metrics;
            # node_name covers OS-level metrics. In most PMM setups they match,
            # but a host can run multiple DB services, so we offer both.
            names: set[str] = set()
            for label in ("service_name", "node_name"):
                url = self.base_url + f"/victoriametrics/api/v1/label/{label}/values"
                try:
                    r = self._session().get(url, timeout=10)
                    r.raise_for_status()
                    d = r.json()
                    if d.get("status") == "success":
                        names.update(v for v in d.get("data", []) if v)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Label values API failed for %s: %s", label, exc)

            if names:
                return sorted(names)

            # Fallback: aggregate node_name from several key metrics
            # to maximise coverage across MySQL, MongoDB, PostgreSQL, OS
            queries = [
                "mysql_global_status_threads_connected",
                "mongodb_connections",
                "node_memory_MemAvailable_bytes",
                "mysql_slave_status_seconds_behind_master",
                "pg_up",
            ]
            names: set[str] = set()
            for q in queries:
                for item in self._q(q):
                    n = item["metric"].get("node_name", "")
                    if n:
                        names.add(n)
            return sorted(names)

        return _cached("all_node_names", _fetch)


# ── Singleton ─────────────────────────────────────────────────────────

_pmm: PMMService | None = None


def get_pmm_service() -> PMMService | None:
    global _pmm
    if _pmm is None:
        from flask import current_app
        url = current_app.config.get("PMM_URL", "")
        key = current_app.config.get("PMM_API_KEY", "")
        if url and key:
            verify = current_app.config.get("PMM_VERIFY_SSL", False)
            _pmm = PMMService(url, key, verify_ssl=verify)
    return _pmm


def clear_cache() -> None:
    _cache.clear()
    global _pmm
    _pmm = None   # also reset session so new config is picked up
