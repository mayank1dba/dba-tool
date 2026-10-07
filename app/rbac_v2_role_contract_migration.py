"""
One-time, explicit migration mechanism for applying a corrected
ROLE_PERMISSIONS contract (see app/rbac_v2_seed.py's "Role contract"
section) to the 4 built-in system roles in an EXISTING database.

seed_rbac_v2() is deliberately additive-only (it can create a missing
RolePermission row, never remove one) -- this module is the separate,
explicit synchronization step that complements it, following the same
"deliberate, single, operator-run step" philosophy as init_rbac_v2.py
itself (see that file's own module docstring on why this app never
seeds/migrates RBAC data automatically at boot).

Usage (always dry-run first):
    from app import create_app
    from app.rbac_v2_role_contract_migration import migrate_rbac_role_contract
    app = create_app()
    diff = migrate_rbac_role_contract(app)              # apply=False, nothing written
    # ... review diff ...
    result = migrate_rbac_role_contract(app, apply=True)  # now actually applies it

Never auto-run at app boot. Never folded into seed_rbac_v2(). Never
touches a custom (non-system) role -- SYSTEM_ROLE_KEYS below is a fixed
4-item tuple; the only Role rows ever read or written are
`Role.query.filter_by(key=<one of those 4>, is_system=True)`, so there
is no code path by which a custom role's grants could even be read,
let alone changed. Never touches ToolUser.role_id -- no user is ever
reassigned to a different role by this module.
"""

import logging

from app.extensions import db
from app.models.rbac import Permission, Role, RolePermission
from app.rbac_v2_seed import ROLE_PERMISSIONS

logger = logging.getLogger(__name__)

SYSTEM_ROLE_KEYS = ("admin", "dba", "readonly", "viewer")


def migrate_rbac_role_contract(app, apply: bool = False) -> dict:
    """
    Computes (and, if apply=True, applies) the diff between each of the
    4 built-in system roles' LIVE grants and ROLE_PERMISSIONS' current
    canonical target for that role.

    The diff is always computed fresh from live DB state on every call
    -- never assumed from a prior run or a fixed starting point -- so
    this is idempotent and safe to call repeatedly: a second call with
    apply=True after a successful apply reports (and would apply) zero
    further changes for every role, and a call after a partial/failed
    apply still converges correctly next time, since each role's
    to_add/to_remove is recomputed independently from whatever state
    the DB is actually in.

    Returns {role_key: {"to_add": [...], "to_remove": [...],
    "current_count": int, "target_count": int}}, one entry per role in
    SYSTEM_ROLE_KEYS. With apply=False (the default), this is the
    complete report of what an apply=True call WOULD do, and nothing is
    written -- this is the dry-run / review step. With apply=True, the
    identical diffs are computed first, then applied inside a single
    transaction: either every role's grants converge to their target
    set, or (on any exception) none of them change at all -- there is
    no partial-commit path.
    """
    with app.app_context():
        role_rows = {}
        diffs = {}
        summary = {}

        for role_key in SYSTEM_ROLE_KEYS:
            role = Role.query.filter_by(key=role_key, is_system=True).first()
            if role is None:
                raise RuntimeError(
                    f"System role {role_key!r} not found -- run seed_rbac_v2() first."
                )
            role_rows[role_key] = role

            current_keys = {p.key for p in role.permissions}
            target_keys = set(ROLE_PERMISSIONS[role_key])

            to_add = sorted(target_keys - current_keys)
            to_remove = sorted(current_keys - target_keys)

            diffs[role_key] = (to_add, to_remove)
            summary[role_key] = {
                "to_add": to_add,
                "to_remove": to_remove,
                "current_count": len(current_keys),
                "target_count": len(target_keys),
            }

        if not apply:
            return summary

        try:
            permissions_by_key = {p.key: p for p in Permission.query.all()}

            for role_key in SYSTEM_ROLE_KEYS:
                role = role_rows[role_key]
                to_add, to_remove = diffs[role_key]

                if to_remove:
                    remove_ids = [permissions_by_key[key].id for key in to_remove]
                    RolePermission.query.filter(
                        RolePermission.role_id == role.id,
                        RolePermission.permission_id.in_(remove_ids),
                    ).delete(synchronize_session=False)

                for key in to_add:
                    perm = permissions_by_key[key]
                    already_exists = RolePermission.query.filter_by(
                        role_id=role.id, permission_id=perm.id,
                    ).first()
                    if already_exists is None:
                        db.session.add(RolePermission(role_id=role.id, permission_id=perm.id))

            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception(
                "RBAC role-contract migration failed -- rolled back, no partial changes applied."
            )
            raise

        logger.warning(
            "RBAC role-contract migration applied: %s",
            {k: {"added": v["to_add"], "removed": v["to_remove"]} for k, v in summary.items()},
        )
        return summary
