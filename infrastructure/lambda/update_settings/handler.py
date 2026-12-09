"""
update_settings: change a project's run settings while it runs — PUT /projects/{projectId}/settings.

Body: {"patience": <int>}. Owner or admin (a write action, like Start/Stop and guidance).
- patience: stop the research after this many consecutive steps with no kept improvement; 0 disables it.

Takes effect at the next research step: the researcher re-reads the project record at the top of every loop
iteration. Lowering patience to or below the current run of steps without a kept improvement makes the
researcher stop at its next check, as if patience had been exhausted ("patience exhausted").

The budget has its own endpoint (update_budget), because it moves money between the project and the owner.
"""

import solution_user_agent  # noqa: F401 - must be first: tags AWS SDK calls (SO0382)
import json
import os
import re

import boto3
from botocore.exceptions import ClientError

from ar_authz import caller, is_admin, forbidden

dynamodb = boto3.resource("dynamodb")

PROJECTS_TABLE = os.environ["PROJECTS_TABLE"]

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_MAX_PATIENCE = 1000


def _resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body, default=str)}


def _patience(body):
    """The new patience as an int, or an error message."""
    v = body.get("patience")
    # an int (not a bool, which is an int in Python) or a string of digits, as the create form sends either
    if isinstance(v, int) and not isinstance(v, bool):
        n = v
    elif isinstance(v, str) and re.fullmatch(r"\s*\d+\s*", v):
        n = int(v)
    else:
        return None, "Provide an integer 'patience' (0 disables it)."
    if not 0 <= n <= _MAX_PATIENCE:
        return None, f"Patience must be between 0 and {_MAX_PATIENCE} steps (0 disables it)."
    return n, None


def handler(event, context):
    project_id = (event.get("pathParameters") or {}).get("projectId", "")
    if not _SLUG_RE.match(project_id or ""):
        return _resp(400, {"error": "Invalid project id"})
    try:
        body = json.loads(event.get("body") or "{}")
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return _resp(400, {"error": "The body must be a JSON object."})
    unknown = sorted(set(body) - {"patience"})
    if unknown:
        return _resp(400, {"error": f"Unknown setting(s): {', '.join(unknown)}. Changeable: patience."})
    patience, err = _patience(body)
    if err:
        return _resp(400, {"error": err})

    projects = dynamodb.Table(PROJECTS_TABLE)
    project = projects.get_item(Key={"project_id": project_id}, ConsistentRead=True).get("Item")
    if not project:
        return _resp(404, {"error": "Project not found"})
    if not is_admin(project, caller(event)):
        return forbidden("Only the project owner or an admin can change the project settings.")
    if project.get("status") in ("deleting", "provisioning", "provision_failed"):
        return _resp(400, {"error": f"Cannot change the settings of a '{project['status']}' project."})

    old = project.get("patience")
    if old is not None and str(old) == str(patience):
        return _resp(200, {"project_id": project_id, "patience": str(patience), "unchanged": True})
    try:
        projects.update_item(
            Key={"project_id": project_id}, UpdateExpression="SET patience = :p",
            ConditionExpression="attribute_exists(project_id)",
            ExpressionAttributeValues={":p": str(patience)})
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _resp(404, {"error": "Project not found"})
        raise
    return _resp(200, {"project_id": project_id, "patience": str(patience), "previous_patience": old})
