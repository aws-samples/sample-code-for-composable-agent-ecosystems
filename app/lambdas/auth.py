"""Shared auth module — extract Amazon Cognito claims from Amazon API Gateway authorizer context.

The Amazon Cognito Authorizer on Amazon API Gateway validates the JWT signature and expiry.
By the time the Lambda runs, the token is guaranteed valid. We just read the claims.
"""
import json
import os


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


def auth_error_response(status=401, message="Unauthorized"):
    """Return an API Gateway-compatible error response."""
    return {
        "statusCode": status,
        "headers": {"Access-Control-Allow-Origin": os.environ.get("CORS_ORIGIN", "*")},
        "body": json.dumps({"message": message}),
    }
