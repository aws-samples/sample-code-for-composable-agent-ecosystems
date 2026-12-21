"""List all agents from all ecosystem YAMLs in S3."""
import os, sys, json, boto3, yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from auth import require_auth, is_admin

BUCKET = os.environ["ECOSYSTEMS_BUCKET"]
# Amazon S3 client
s3 = boto3.client("s3")

def handler(event, context):
    try:
        user = require_auth(event)
    except PermissionError:
        return {"statusCode": 401, "headers": {"Access-Control-Allow-Origin": os.environ.get("CORS_ORIGIN", "*")}, "body": json.dumps({"message": "Unauthorized"})}
    admin = is_admin(user)
    resp = s3.list_objects_v2(Bucket=BUCKET, Prefix="ecosystems/")
    agents = []
    for obj in resp.get("Contents", []):
        key = obj["Key"]
        if not key.endswith(".yaml"): continue
        body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        config = yaml.safe_load(body)
        if not isinstance(config, dict):
            continue
        # Hide other users' private ecosystems. Visible: platform, ownerless (legacy), own, or admin.
        owner = config.get("owner") or ""
        if not (admin or config.get("platform") or not owner or owner == user["user_id"]):
            continue
        ecosystem_name = config.get("ecosystem", {}).get("name", key.split("/")[-1].replace(".yaml", ""))
        for agent in config.get("agents", []):
            agents.append({
                "agent_id": agent.get("id"),
                "name": agent.get("name", agent.get("id")),
                "ecosystem": ecosystem_name,
                "swarm": agent.get("swarm", ""),
                "tools": agent.get("tools", []),
                "depends_on": agent.get("depends_on", []),
                "status": "registered",
            })
    return {"statusCode": 200, "headers": {"Access-Control-Allow-Origin": os.environ.get("CORS_ORIGIN", "*")}, "body": json.dumps(agents)}
