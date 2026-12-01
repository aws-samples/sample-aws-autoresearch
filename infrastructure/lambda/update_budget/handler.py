"""
update_budget: change the max budget of an existing project — PUT /projects/{projectId}/budget.

Body: {"budget_usd": <new max budget>}. Owner only. The project's budget is a reservation from the
owner's user budget (create_project reserves it, delete_project refunds the unspent part), so the
change moves the difference between the two:
- raise: the difference is reserved from the owner's balance (rejected if the balance is too small);
- lower: the difference is refunded; the new budget cannot go below what the project has spent.

Works while the project is running: the researcher re-reads `budget_usd` every loop iteration.
Two conditional writes keep the accounting exact under concurrent calls: the user balance is moved
first (guarded by `budget >= :delta` on a raise), then the project row is updated only if its budget is
still the value we read. If that second write loses a race, the balance move is reverted.
"""

import solution_user_agent  # noqa: F401 - must be first: tags AWS SDK calls (SO0382)
import json
import os
import re
from decimal import Decimal, InvalidOperation

import boto3
from botocore.exceptions import ClientError

from ar_authz import caller, is_owner, forbidden

dynamodb = boto3.resource("dynamodb")

PROJECTS_TABLE = os.environ["PROJECTS_TABLE"]
USERS_TABLE = os.environ["USERS_TABLE"]

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_MIN_BUDGET = Decimal(1)           # same floor as create_project: must be > $1
_MAX_BUDGET = Decimal(1_000_000)   # sanity cap against typos / overflow


def _resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body, default=str)}


def _dec(v):
    return Decimal(str(v if v is not None else 0))


def _is_conditional_failure(e):
    return e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def handler(event, context):
    project_id = (event.get("pathParameters") or {}).get("projectId", "")
    if not _SLUG_RE.match(project_id or ""):
        return _resp(400, {"error": "Invalid project id"})

    try:
        new = Decimal(str(json.loads(event.get("body") or "{}")["budget_usd"]))
        if not new.is_finite():
            raise InvalidOperation
    except Exception:  # noqa: BLE001 - missing key, bad JSON, non-numeric, NaN/Infinity
        return _resp(400, {"error": "Provide a numeric 'budget_usd'."})
    if not _MIN_BUDGET < new <= _MAX_BUDGET:
        return _resp(400, {"error": f"Project budget must be greater than $1 and at most ${_MAX_BUDGET}."})

    projects = dynamodb.Table(PROJECTS_TABLE)
    users = dynamodb.Table(USERS_TABLE)

    project = projects.get_item(Key={"project_id": project_id}, ConsistentRead=True).get("Item")
    if not project:
        return _resp(404, {"error": "Project not found"})
    if not is_owner(project, caller(event)):
        return forbidden("Only the project owner can change the project budget.")
    if project.get("status") in ("deleting", "provisioning", "provision_failed"):
        return _resp(400, {"error": f"Cannot change the budget of a '{project['status']}' project."})
    if not project.get("budget_reserved"):
        return _resp(400, {"error": "This project did not reserve its budget from a user balance."})

    old_raw = project.get("budget_usd", "0")
    old, spent = _dec(old_raw), _dec(project.get("spent_usd"))
    if new < spent:
        return _resp(400, {"error": f"New budget cannot be below the ${spent:.2f} already spent."})
    delta = new - old
    if delta == 0:
        return _resp(200, {"project_id": project_id, "budget_usd": str(old), "unchanged": True})

    owner = project["owner"]
    # 1. Move the difference on the owner's balance (a raise needs enough balance).
    try:
        kw = {"ConditionExpression": "budget >= :d"} if delta > 0 else {}
        users.update_item(
            Key={"user_sub": owner}, UpdateExpression="SET budget = budget - :d",
            ExpressionAttributeValues={":d": delta}, **kw)
    except ClientError as e:
        if _is_conditional_failure(e):
            return _resp(400, {"error": "Insufficient budget. Ask a budget administrator to grant you more."})
        raise

    # 2. Set the new project budget, only if nobody changed it since we read it.
    try:
        projects.update_item(
            Key={"project_id": project_id}, UpdateExpression="SET budget_usd = :n",
            ConditionExpression="budget_usd = :o AND budget_reserved = :t",
            ExpressionAttributeValues={":n": str(new), ":o": old_raw, ":t": True})
    except Exception as e:  # noqa: BLE001 - revert the balance move whatever the cause
        users.update_item(
            Key={"user_sub": owner}, UpdateExpression="SET budget = budget + :d",
            ExpressionAttributeValues={":d": delta})
        if isinstance(e, ClientError) and _is_conditional_failure(e):
            return _resp(409, {"error": "The project budget changed concurrently. Reload and try again."})
        raise

    balance = users.get_item(Key={"user_sub": owner}, ConsistentRead=True).get("Item", {}).get("budget", 0)
    return _resp(200, {"project_id": project_id, "budget_usd": str(new), "previous_budget_usd": str(old),
                       "user_budget": float(balance)})
