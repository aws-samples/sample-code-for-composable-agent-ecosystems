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


# Run attachments are uploaded by presign-upload to "<draftId>/inputs/<filename>" at the top of
# the runs bucket. A ref is trusted only when it has exactly that shape in that bucket.
_DRAFT_ID = re.compile(r"\A[A-Za-z0-9_-]{1,100}\Z")
_RESERVED_ROOTS = frozenset({"runs", "guidance", "evaluations", "ecosystems"})


def attachment_location(ref, runs_bucket):
    """(bucket, key) for a client-supplied attachment ref, or None when it is not an upload
    in the runs bucket. Accepts only s3://<runs bucket>/<draftId>/inputs/<filename>, so a ref
    cannot name the ecosystems bucket, another bucket, or runs/, guidance/, ecosystems/ keys.
    Fails closed when the runs bucket is not configured."""
    if not (runs_bucket and isinstance(ref, str) and ref.startswith("s3://")):
        return None
    bucket, _, key = ref[5:].partition("/")
    if bucket != runs_bucket:
        return None
    parts = key.split("/")
    if len(parts) != 3:
        return None
    draft, inputs, fname = parts
    if not _DRAFT_ID.match(draft) or draft in _RESERVED_ROOTS or inputs != "inputs":
        return None
    if not fname or len(fname) > 255 or fname in (".", "..") or "\\" in fname \
            or any(ord(c) < 32 for c in fname):
        return None
    return bucket, key


def _uploader_key(draft):
    return f"{draft}/_uploader.json"


def _read_uploader(s3_client, runs_bucket, draft):
    """user_id that owns an upload draft (<draft>/_uploader.json), "" when there is no record.
    Other S3 errors propagate so callers fail closed."""
    try:
        obj = s3_client.get_object(Bucket=runs_bucket, Key=_uploader_key(draft))
    except s3_client.exceptions.NoSuchKey:
        return ""
    try:
        return str((json.loads(obj["Body"].read()) or {}).get("user_id") or "")
    except (ValueError, AttributeError):
        return ""


def claim_upload_draft(s3_client, runs_bucket, draft, user_id):
    """Bind an upload draft id to its first uploader. True when user_id owns the draft
    afterwards; False when another user owns it or the draft already holds files with no
    record (uploaded before draft ownership existed), which nobody can claim by uploading."""
    if not (runs_bucket and draft and user_id):
        return False
    owner = _read_uploader(s3_client, runs_bucket, draft)
    if owner:
        return owner == user_id
    if s3_client.list_objects_v2(Bucket=runs_bucket, Prefix=f"{draft}/", MaxKeys=1).get("KeyCount"):
        return False
    try:
        s3_client.put_object(Bucket=runs_bucket, Key=_uploader_key(draft), IfNoneMatch="*",
                             Body=json.dumps({"user_id": user_id}).encode("utf-8"),
                             ContentType="application/json")
    except Exception as e:  # noqa: BLE001 — lost a race: whoever wrote first owns the draft
        code = str((getattr(e, "response", None) or {}).get("Error", {}).get("Code", ""))
        if code not in ("PreconditionFailed", "ConditionalRequestConflict"):
            raise
        return _read_uploader(s3_client, runs_bucket, draft) == user_id
    return True


def can_use_attachment(user, s3_client, runs_bucket, ref, acl=None):
    """True when the caller may attach this ref to a run or planner turn: the ref must be a run
    upload (attachment_location) and the draft must be the caller's own or the caller an admin.
    Drafts with no uploader record (uploaded before ownership was recorded) are usable only by
    the owner of the ecosystem in `acl` (or anyone in a single-tenant deployment).
    S3 errors other than a missing record propagate, so callers fail closed."""
    loc = attachment_location(ref, runs_bucket)
    if not loc:
        return False
    if is_admin(user):
        return True
    uid = user.get("user_id") or ""
    if not uid:
        return False
    owner = _read_uploader(s3_client, runs_bucket, loc[1].split("/", 1)[0])
    if owner:
        return owner == uid
    if single_tenant():
        return True
    return bool(acl) and acl.get("exists", True) and can_modify_ecosystem(user, acl)


def usable_attachments(user, s3_client, runs_bucket, attachments):
    """The subset of client-supplied attachments the caller may use in a planner turn (no
    ecosystem context, so drafts without an uploader record are excluded). Errors drop the item."""
    out = []
    for a in attachments if isinstance(attachments, list) else []:
        if not isinstance(a, dict):
            continue
        try:
            if can_use_attachment(user, s3_client, runs_bucket, a.get("ref") or a.get("content") or "", None):
                out.append(a)
        except Exception as e:  # noqa: BLE001
            print(f"[authz] attachment check failed: {type(e).__name__}: {e}")
    return out


def auth_error_response(status=401, message="Unauthorized"):
    """Return an API Gateway-compatible error response."""
    return {
        "statusCode": status,
        "headers": {"Access-Control-Allow-Origin": os.environ.get("CORS_ORIGIN", "*")},
        "body": json.dumps({"message": message}),
    }
