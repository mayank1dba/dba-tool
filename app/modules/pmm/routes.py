"""
PMM API routes.

GET  /pmm/api/status         — PMM connectivity check
GET  /pmm/api/metrics        — full metrics payload for dashboard
POST /pmm/api/clear-cache    — force refresh metrics cache
GET  /pmm/api/nodes          — list all PMM-monitored nodes

RBAC V2 (Phase 3C): all 5 routes now require permission_required("pmm.view")
— a single-tier permission (view + the low-risk cache-clear action share
one key, matching this module's original login_required-only/any-role
access exactly; see app/rbac_v2_seed.py). Zero effective access changed.
"""

import logging
from flask import Blueprint, jsonify, request

from app.auth import permission_required

logger = logging.getLogger(__name__)

pmm_bp = Blueprint("pmm", __name__)


@pmm_bp.route("/api/status")
@permission_required("pmm.view")
def status():
    from app.modules.pmm.pmm_service import get_pmm_service
    svc = get_pmm_service()
    if not svc:
        return jsonify({"connected": False, "reason": "PMM_URL or PMM_API_KEY not set in .env"})
    reachable = svc.is_reachable()
    return jsonify({"connected": reachable,
                    "reason": "OK" if reachable else "PMM server not reachable"})


@pmm_bp.route("/api/metrics")
@permission_required("pmm.view")
def metrics():
    from app.modules.pmm.pmm_service import get_pmm_service
    svc = get_pmm_service()
    pmm_connected = False
    summary = {}
    node_metrics = []
    connection_saturation = []
    replica_lags = []
    timeseries = {}
    storage = []

    if svc:
        try:
            pmm_connected = svc.is_reachable()
        except Exception:  # noqa: BLE001
            pmm_connected = False

    if pmm_connected and svc:
        try:
            summary               = svc.get_summary_metrics()
            node_metrics          = svc.get_node_metrics()
            connection_saturation = svc.get_connection_saturation()
            replica_lags          = svc.get_replica_lags()
            timeseries            = svc.get_timeseries()
            storage               = svc.get_storage_per_node()
        except Exception as exc:  # noqa: BLE001
            logger.warning("PMM metrics fetch error: %s", exc)

    return jsonify({
        "pmm_connected":          pmm_connected,
        "summary":                summary,
        "node_metrics":           node_metrics,
        "connection_saturation":  connection_saturation,
        "replica_lags":           replica_lags,
        "timeseries":             timeseries,
        "storage":                storage,
    })


@pmm_bp.route("/api/node-metrics")
@permission_required("pmm.view")
def node_metrics():
    """Per-node metrics — used by Health page to show CPU/memory per server card."""
    from app.modules.pmm.pmm_service import get_pmm_service
    svc = get_pmm_service()
    if not svc:
        return jsonify([])
    try:
        return jsonify(svc.get_node_metrics())
    except Exception as exc:  # noqa: BLE001
        logger.warning("Node metrics fetch error: %s", exc)
        return jsonify([])


@pmm_bp.route("/api/clear-cache", methods=["POST"])
@permission_required("pmm.view")
def clear_cache():
    from app.modules.pmm.pmm_service import clear_cache as _clear
    _clear()
    return jsonify({"ok": True})


@pmm_bp.route("/api/node-names")
@permission_required("pmm.view")
def node_names():
    """
    List all node_name values currently in PMM.
    Used by the server edit page to let the DBA pick the right PMM node.
    """
    from app.modules.pmm.pmm_service import get_pmm_service
    svc = get_pmm_service()
    if not svc:
        return jsonify({"ok": False, "names": []})
    try:
        names = svc.get_all_node_names()
        return jsonify({"ok": True, "names": names})
    except Exception as exc:  # noqa: BLE001
        logger.warning("PMM node names fetch error: %s", exc)
        return jsonify({"ok": False, "names": []})
