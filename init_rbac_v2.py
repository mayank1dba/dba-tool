"""
One-time setup script: creates and seeds the RBAC V2 foundation tables
(roles, permissions, role_permissions) and backfills tool_users.role_id
from the existing ToolUser.role enum.

Run once after deploying this change set:
    python init_rbac_v2.py

Safe to run again — every step is idempotent (see app/rbac_v2_seed.py).

IMPORTANT: this script only builds the new RBAC V2 foundation. It does
NOT change how any existing route authorizes a request — every route
still uses role_required()/min_role_required() exactly as before. See
app/models/rbac.py's module docstring for why.

This does NOT touch any customer/monitored database server — only the
tool's own inventory database, same scope as init_db.py.
"""

from dotenv import load_dotenv

load_dotenv()

from app import create_app  # noqa: E402
from app.rbac_v2_seed import seed_rbac_v2  # noqa: E402


def main() -> None:
    app = create_app()
    summary = seed_rbac_v2(app)
    print("RBAC V2 foundation seeded (or already present).")
    for key, value in summary.items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
