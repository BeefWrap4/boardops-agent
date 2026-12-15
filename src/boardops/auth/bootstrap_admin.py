"""企业生产冷启动管理员引导 CLI。

用法：
    BOOTSTRAP_ADMIN_PASSWORD='<16+ chars>' uv run python -m boardops.auth.bootstrap_admin
    或：
    uv run python -m boardops.auth.bootstrap_admin --username admin --password '<16+ chars>' --tenant default
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid

from boardops.auth.crypto import hash_password
from boardops.config import get_settings
from boardops.ops.pg_store import PostgresTraceStore
from boardops.ops.trace_store import TraceAndMemoryStore


def bootstrap_admin_user(
    *,
    username: str,
    password: str,
    tenant_id: str = "default",
    display_name: str = "Platform Administrator",
    reset_password: bool = False,
) -> dict[str, object]:
    clean_user = username.strip()
    if not clean_user or len(clean_user) > 64:
        raise ValueError("username must be 1..64 characters")
    if len(password) < 16:
        raise ValueError("bootstrap admin password must be at least 16 characters")

    settings = get_settings()
    store = (
        PostgresTraceStore(settings.pg_dsn, require_rls=settings.pg_require_rls)
        if settings.pg_dsn.strip()
        else TraceAndMemoryStore(settings.trace_db_path)
    )
    try:
        if hasattr(store, "ensure_tenant_exists"):
            store.ensure_tenant_exists(
                tenant_id=tenant_id,
                name="Default Hardware Ops Org" if tenant_id == "default" else f"Org ({tenant_id})",
                quota_rpm=settings.distributed_rate_limit_per_min,
                quota_daily_tokens=settings.default_tenant_daily_tokens,
                allowed_models=["*"],
            )
        existing = store.get_user_by_username(clean_user)
        if existing is not None:
            if not reset_password:
                return {
                    "action": "exists",
                    "user_id": existing["user_id"],
                    "username": clean_user,
                    "tenant_id": existing["tenant_id"],
                }
            store.update_user(
                user_id=existing["user_id"],
                tenant_id=existing["tenant_id"],
                role="platform_admin",
                security_clearance=2,
                is_active=True,
                password_hash=hash_password(password),
            )
            return {
                "action": "password_reset",
                "user_id": existing["user_id"],
                "username": clean_user,
                "tenant_id": existing["tenant_id"],
            }

        uid = f"u_admin_{uuid.uuid4().hex[:8]}"
        try:
            store.create_user(
                user_id=uid,
                tenant_id=tenant_id,
                username=clean_user,
                display_name=display_name,
                password_hash=hash_password(password),
                role="platform_admin",
                dept="admin",
                security_clearance=2,
            )
        except Exception:
            concurrent = store.get_user_by_username(clean_user)
            if concurrent is not None:
                return {
                    "action": "exists",
                    "user_id": concurrent["user_id"],
                    "username": clean_user,
                    "tenant_id": concurrent["tenant_id"],
                }
            raise
        return {"action": "created", "user_id": uid, "username": clean_user, "tenant_id": tenant_id}
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Bootstrap initial BoardOps platform_admin account."
    )
    parser.add_argument("--username", default=os.getenv("BOOTSTRAP_ADMIN_USERNAME", "admin"))
    parser.add_argument("--password", default=os.getenv("BOOTSTRAP_ADMIN_PASSWORD", ""))
    parser.add_argument("--tenant", default=os.getenv("SYSTEM_ADMIN_TENANT", "default"))
    parser.add_argument("--display-name", default="Platform Administrator")
    parser.add_argument(
        "--reset-password", action="store_true", help="Reset password if admin already exists"
    )
    args = parser.parse_args(argv)
    if not args.password:
        print(
            "Error: provide --password or set BOOTSTRAP_ADMIN_PASSWORD (>=16 chars).",
            file=sys.stderr,
        )
        return 2
    res = bootstrap_admin_user(
        username=args.username,
        password=args.password,
        tenant_id=args.tenant,
        display_name=args.display_name,
        reset_password=args.reset_password,
    )
    print(f"Bootstrap admin complete: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
