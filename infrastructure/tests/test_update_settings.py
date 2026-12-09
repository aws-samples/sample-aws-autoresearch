"""update_settings — owner/admin changes a running project's patience (moto DynamoDB).

Run from infrastructure/:  python -m pytest -q tests
"""

import importlib.util
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "lambda_layers", "authz", "python"))

OWNER, ADMIN, OTHER = "owner-sub", "admin-sub", "other-sub"


def _load():
    spec = importlib.util.spec_from_file_location(
        "update_settings_handler", os.path.join(HERE, "..", "lambda", "update_settings", "handler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("PROJECTS_TABLE", "P")
    with mock_aws():
        ddb = boto3.resource("dynamodb")
        ddb.create_table(TableName="P", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "project_id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "project_id", "AttributeType": "S"}])
        ddb.Table("P").put_item(Item={"project_id": "demo", "owner": OWNER, "admins": {ADMIN: "a"},
                                      "status": "active", "patience": "10", "budget_usd": "250.0"})
        yield _load(), ddb


def _call(h, body, sub=OWNER, project="demo"):
    ev = {"pathParameters": {"projectId": project}, "body": body if isinstance(body, str) else json.dumps(body),
          "requestContext": {"authorizer": {"jwt": {"claims": {"sub": sub, "username": "u"}}}}}
    r = h.handler(ev, None)
    return r["statusCode"], json.loads(r["body"])


def _patience(ddb):
    return ddb.Table("P").get_item(Key={"project_id": "demo"})["Item"]["patience"]


def test_owner_lowers_patience_of_a_running_project(env):
    h, ddb = env
    code, body = _call(h, {"patience": 3})
    assert code == 200 and body["patience"] == "3" and body["previous_patience"] == "10"
    assert _patience(ddb) == "3"                       # stored as a string, as create_project stores it
    item = ddb.Table("P").get_item(Key={"project_id": "demo"})["Item"]
    assert item["status"] == "active" and item["budget_usd"] == "250.0"     # nothing else changes


def test_admin_may_change_it_and_a_viewer_may_not(env):
    h, ddb = env
    assert _call(h, {"patience": "4"}, sub=ADMIN)[0] == 200 and _patience(ddb) == "4"
    assert _call(h, {"patience": 5}, sub=OTHER)[0] == 403 and _patience(ddb) == "4"


def test_zero_disables_and_unchanged_is_reported(env):
    h, ddb = env
    assert _call(h, {"patience": 0})[1]["patience"] == "0"
    code, body = _call(h, {"patience": 0})
    assert code == 200 and body.get("unchanged") is True


@pytest.mark.parametrize("bad", [{"patience": -1}, {"patience": 1001}, {"patience": True}, {"patience": 2.5},
                                 {"patience": "x"}, {}, {"patience": 3, "budget_usd": 1}, "[]", "not json"])
def test_bad_bodies_are_refused(env, bad):
    h, ddb = env
    assert _call(h, bad)[0] == 400 and _patience(ddb) == "10"


def test_missing_and_provisioning_projects(env):
    h, ddb = env
    assert _call(h, {"patience": 3}, project="nope")[0] == 404
    assert _call(h, {"patience": 3}, project="Bad_Id")[0] == 400
    ddb.Table("P").update_item(Key={"project_id": "demo"}, UpdateExpression="SET #s = :s",
                               ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": "provisioning"})
    assert _call(h, {"patience": 3})[0] == 400 and _patience(ddb) == "10"
