"""Shared auth module — extract Amazon Cognito claims from Amazon API Gateway authorizer context.

The Amazon Cognito Authorizer on Amazon API Gateway validates the JWT signature and expiry.
By the time the Lambda runs, the token is guaranteed valid. We just read the claims.
"""
import json
import os
import re


def get_user_from_event(event):
    """Extract userId, email, and groups from Cognito authorizer claims."""
    claims = event.get("requestContext", {}).get("authorizer", {}).get("claims", {})
    if not claims or not claims.get("sub"):
        return {"user_id": "", "email": "", "groups": []}

    groups = claims.get("cognito:groups", "")
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    elif not isinstance(groups, list):
        groups = []

    return {
        "user_id": claims["sub"],
        "email": claims.get("email", ""),
        "groups": groups,
    }


def is_admin(user):
    return "admin" in user.get("groups", [])


def require_auth(event):
    """Returns user dict or raises PermissionError."""
    user = get_user_from_event(event)
    if not user["user_id"]:
        raise PermissionError("Unauthorized")
    return user


def is_direct_invoke(event):
    """True when the event did not come through API Gateway (no requestContext).

    Only callers holding lambda:InvokeFunction can produce such an event (e.g. apply-eco-patch
    asking save-ecosystem to recompile), so it is an IAM-authenticated internal call. API
    Gateway always populates requestContext, so HTTP callers can never take this path.
    """
    return "requestContext" not in (event or {})


def load_ecosystem_acl(s3_client, bucket, eco_id):
    """Read an ecosystem's access-control fields from its YAML in S3.

    Returns {"exists": bool, "owner": str, "platform": bool}. A missing object returns
    exists=False. Any other S3 or parse error propagates, so callers fail closed (HTTP 500)
    instead of treating an unreadable ecosystem as ownerless.
    """
    import yaml  # imported lazily; not every consumer of this module bundles PyYAML

    eco_id = str(eco_id or "")
    if not eco_id or "/" in eco_id or ".." in eco_id:
        return {"exists": False, "owner": "", "platform": False}
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=f"ecosystems/{eco_id}.yaml")
    except s3_client.exceptions.NoSuchKey:
        return {"exists": False, "owner": "", "platform": False}
    cfg = yaml.safe_load(obj["Body"].read()) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    eco = cfg.get("ecosystem") if isinstance(cfg.get("ecosystem"), dict) else {}
    return {
        "exists": True,
        "owner": str(cfg.get("owner") or ""),
        "platform": bool(cfg.get("platform") or eco.get("platform")),
    }


def can_modify_ecosystem(user, acl):
    """Owner-or-admin write check. Fails closed: an ecosystem with no recorded owner, or a
    platform ecosystem, can only be modified by an admin."""
    if is_admin(user):
        return True
    if acl.get("platform"):
        return False
    owner = acl.get("owner", "")
    return bool(owner) and owner == user.get("user_id")


def can_read_ecosystem(user, acl):
    """Read check for the ecosystem definition: owner, admin, or any platform ecosystem
    (platform ecosystems are shared templates). Ownerless non-platform ecosystems are
    admin-only (fail closed)."""
    return bool(acl.get("platform")) or single_tenant() or can_modify_ecosystem(user, acl)


# Session ids are "<ecosystem-id>-<8 hex>" (websocket launch, runs-api resume, optimizer).
_SESSION_SUFFIX = re.compile(r"-[0-9a-f]{8}\Z")
# Eval-harness runs (runs-api _eval_launch) are named eval-<eco id, truncated to 40>-<UTC ts>-<6 hex>.
# The ecosystem id is truncated, so it is NOT parsed from the name: eval runs are resolved through
# the server-written launcher record (runs/<session>/_owner.json), which stores the full id.
_EVAL_SESSION = re.compile(r"\Aeval-.+-\d{8}T\d{6}Z-[0-9a-f]{6}\Z")


def ecosystem_id_from_session(session_id):
    """Ecosystem id encoded in a session id, or "" when the id does not have that shape."""
    sid = str(session_id or "")
    if not sid or "/" in sid or ".." in sid:
        return ""
    m = _SESSION_SUFFIX.search(sid)
    return sid[: m.start()] if m else ""


def single_tenant():
    """True in a single-tenant (exported solo) deployment, where access is already gated by
    that deployment's own user pool and the ecosystem YAML keeps the original platform owner
    id, which never matches the solo operator. Set TESSERA_SINGLE_TENANT=true only there."""
    return os.environ.get("TESSERA_SINGLE_TENANT", "").strip().lower() in ("1", "true", "yes", "on")


def _is_missing_key(err):
    code = str((getattr(err, "response", None) or {}).get("Error", {}).get("Code", ""))
    return code in ("NoSuchKey", "404", "NotFound")


def write_run_owner(s3_client, runs_bucket, session_id, user_id, ecosystem_id=None):
    """Record who launched a run (runs/<session>/_owner.json), and for runs whose name does not
    encode the ecosystem (eval runs) the full ecosystem id. Best effort: a failure is logged
    and never blocks the launch (the ecosystem owner and admins keep access)."""
    if not (runs_bucket and session_id and user_id):
        return
    rec = {"user_id": user_id}
    if ecosystem_id:
        rec["ecosystem_id"] = str(ecosystem_id)
    try:
        s3_client.put_object(
            Bucket=runs_bucket, Key=f"runs/{session_id}/_owner.json",
            Body=json.dumps(rec).encode("utf-8"), ContentType="application/json",
        )
    except Exception as e:  # noqa: BLE001
        print(f"[auth] failed to record run owner for {session_id}: {type(e).__name__}: {e}")


def _read_run_marker(s3_client, runs_bucket, session_id):
    """The launcher record as {"user_id", "ecosystem_id"} (empty strings when absent)."""
    empty = {"user_id": "", "ecosystem_id": ""}
    try:
        obj = s3_client.get_object(Bucket=runs_bucket, Key=f"runs/{session_id}/_owner.json")
    except Exception as e:  # noqa: BLE001
        if _is_missing_key(e) or e.__class__.__name__ == "NoSuchKey":
            return empty
        raise
    try:
        rec = json.loads(obj["Body"].read()) or {}
        return {"user_id": str(rec.get("user_id") or ""), "ecosystem_id": str(rec.get("ecosystem_id") or "")}
    except (ValueError, AttributeError):
        return empty


def can_access_run(user, s3_client, ecosystems_bucket, runs_bucket, session_id, expected_eco_id=None):
    """True when the caller may read or act on a run: an admin, the user who launched it
    (runs/<session>/_owner.json), or the owner of the run's ecosystem. Fails closed: an
    unparseable session id, a missing ecosystem, or an ownerless/platform ecosystem with
    no matching launcher denies a non-admin. S3 errors other than a missing key propagate
    so callers return 500 rather than allow.

    Normal runs are named "<eco>-<8hex>", so the ecosystem comes from the name. Eval runs
    (eval-<eco[:40]>-<ts>-<6hex>) truncate the id, so their ecosystem comes from the
    launcher record only; an eval run with no record is admin-only."""
    if is_admin(user):
        return True
    uid = user.get("user_id") or ""
    sid = str(session_id or "")
    if not uid or not sid or "/" in sid or ".." in sid:
        return False
    marker = None
    if _EVAL_SESSION.match(sid):
        if single_tenant():
            return True
        if not runs_bucket:
            return False
        marker = _read_run_marker(s3_client, runs_bucket, sid)
        eco_id = marker["ecosystem_id"]
    else:
        eco_id = ecosystem_id_from_session(sid)
    if not eco_id:
        return False
    if expected_eco_id is not None and eco_id != expected_eco_id:
        return False
    if single_tenant():
        return True
    if marker is None and runs_bucket:
        marker = _read_run_marker(s3_client, runs_bucket, sid)
    if marker and marker["user_id"] == uid:
        return True
    if not ecosystems_bucket:
        return False
    acl = load_ecosystem_acl(s3_client, ecosystems_bucket, eco_id)
    return acl["exists"] and can_modify_ecosystem(user, acl)


def auth_error_response(status=401, message="Unauthorized"):
    """Return an API Gateway-compatible error response."""
    return {
        "statusCode": status,
        "headers": {"Access-Control-Allow-Origin": os.environ.get("CORS_ORIGIN", "*")},
        "body": json.dumps({"message": message}),
    }
