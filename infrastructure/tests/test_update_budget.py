"""update_budget — owner changes a project's max budget against their user balance (moto DynamoDB).

Run from infrastructure/:  python -m pytest -q tests
"""

import importlib.util
import json
import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "lambda_layers", "authz", "python"))

OWNER = "owner-sub"


def _load():
    spec = importlib.util.spec_from_file_location(
        "update_budget_handler", os.path.join(HERE, "..", "lambda", "update_budget", "handler.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-2")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("PROJECTS_TABLE", "P")
    monkeypatch.setenv("USERS_TABLE", "U")
    with mock_aws():
        ddb = boto3.resource("dynamodb")
        ddb.create_table(TableName="P", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "project_id", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "project_id", "AttributeType": "S"}])
        ddb.create_table(TableName="U", BillingMode="PAY_PER_REQUEST",
                         KeySchema=[{"AttributeName": "user_sub", "KeyType": "HASH"}],
                         AttributeDefinitions=[{"AttributeName": "user_sub", "AttributeType": "S"}])
        ddb.Table("U").put_item(Item={"user_sub": OWNER, "budget": Decimal("500")})
        ddb.Table("P").put_item(Item={
            "project_id": "demo", "owner": OWNER, "status": "active", "budget_reserved": True,
            "budget_usd": "200.0", "spent_usd": "117.132486"})
        yield _load(), ddb


def _call(h, budget, sub=OWNER, project="demo", raw=None):
    body = raw if raw is not None else json.dumps({"budget_usd": budget})
    ev = {"pathParameters": {"projectId": project}, "body": body,
          "requestContext": {"authorizer": {"jwt": {"claims": {"sub": sub, "username": "u"}}}}}
    return h.handler(ev, None)


def _state(ddb):
    p = ddb.Table("P").get_item(Key={"project_id": "demo"})["Item"]
    u = ddb.Table("U").get_item(Key={"user_sub": OWNER})["Item"]
    return Decimal(str(p["budget_usd"])), u["budget"]


def test_raise_reserves_difference(env):
    h, ddb = env
    r = _call(h, 500)
    assert r["statusCode"] == 200
    assert _state(ddb) == (Decimal("500"), Decimal("200"))


def test_raise_beyond_balance_rejected_and_nothing_changes(env):
    h, ddb = env
    r = _call(h, 800)   # +600 > 500 balance
    assert r["statusCode"] == 400 and "Insufficient" in json.loads(r["body"])["error"]
    assert _state(ddb) == (Decimal("200"), Decimal("500"))


def test_lower_refunds_but_not_below_spent(env):
    h, ddb = env
    assert _call(h, 150)["statusCode"] == 200
    assert _state(ddb) == (Decimal("150"), Decimal("550"))
    r = _call(h, 100)   # spent is 117.13
    assert r["statusCode"] == 400 and "already spent" in json.loads(r["body"])["error"]
    assert _state(ddb) == (Decimal("150"), Decimal("550"))


def test_same_budget_is_a_noop(env):
    h, ddb = env
    r = _call(h, 200)
    assert r["statusCode"] == 200 and json.loads(r["body"])["unchanged"] is True
    assert _state(ddb) == (Decimal("200"), Decimal("500"))


def test_only_owner(env):
    h, ddb = env
    assert _call(h, 300, sub="someone-else")["statusCode"] == 403
    assert _call(h, 300, sub="")["statusCode"] == 403
    assert _state(ddb) == (Decimal("200"), Decimal("500"))


@pytest.mark.parametrize("bad", [None, "abc", 1, 0, -5, "NaN", "Infinity", 10**9])
def test_invalid_budget(env, bad):
    h, ddb = env
    assert _call(h, bad)["statusCode"] == 400
    assert _state(ddb) == (Decimal("200"), Decimal("500"))


def test_bad_json_and_bad_id(env):
    h, _ = env
    assert _call(h, None, raw="{not json")["statusCode"] == 400
    assert _call(h, 300, project="../x")["statusCode"] == 400
    assert _call(h, 300, project="missing")["statusCode"] == 404


def test_rejects_unreserved_and_deleting_projects(env):
    h, ddb = env
    ddb.Table("P").update_item(Key={"project_id": "demo"}, UpdateExpression="SET #s = :d",
                               ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":d": "deleting"})
    assert _call(h, 300)["statusCode"] == 400
    ddb.Table("P").update_item(Key={"project_id": "demo"}, UpdateExpression="SET #s = :d, budget_reserved = :f",
                               ExpressionAttributeNames={"#s": "status"},
                               ExpressionAttributeValues={":d": "active", ":f": False})
    assert _call(h, 300)["statusCode"] == 400
    assert _state(ddb) == (Decimal("200"), Decimal("500"))


def test_concurrent_change_reverts_balance(env):
    """If the project budget changes between our read and write, the balance move is undone."""
    h, ddb = env
    real = h.dynamodb.Table

    class Racy:
        def __init__(self, t):
            self.t = t

        def get_item(self, **kw):
            item = self.t.get_item(**kw)
            if self.t.name == "P":   # someone else changes the budget right after we read it
                self.t.update_item(Key={"project_id": "demo"}, UpdateExpression="SET budget_usd = :b",
                                   ExpressionAttributeValues={":b": "250.0"})
            return item

        def __getattr__(self, n):
            return getattr(self.t, n)

    h.dynamodb = type("D", (), {"Table": lambda self, n: Racy(real(n))})()
    r = _call(h, 500)
    assert r["statusCode"] == 409
    assert _state(ddb) == (Decimal("250"), Decimal("500"))
