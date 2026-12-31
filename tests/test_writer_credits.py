import ast
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        super().__init__(detail)

source = ast.parse(
    (Path(__file__).resolve().parents[1] / "main.py").read_text()
)

nodes = [
    n for n in source.body
    if (
        isinstance(n, ast.FunctionDef)
        and n.name == "consume_writer_credit"
    ) or (
        isinstance(n, ast.Assign)
        and any(
            isinstance(t, ast.Name) and t.id == "WRITER_PRICE_MAP"
            for t in n.targets
        )
    )
]

for node in nodes:
    if isinstance(node, ast.FunctionDef):
        node.decorator_list = []

env = {
    "HTTPException": HTTPException,
    "firestore": SimpleNamespace(SERVER_TIMESTAMP=0)
}

exec(compile(ast.Module(body=nodes, type_ignores=[]),
             "<isolated-test>", "exec"), env)

consume = env["consume_writer_credit"]

class Ref:
    def __init__(self, data=None):
        self.data = data
        self.children = {}

    def get(self, transaction=None):
        return self

    def to_dict(self):
        return None if self.data is None else dict(self.data)

    def collection(self, name):
        return self

    def document(self, name):
        return self.children.setdefault(name, Ref())

class Transaction:
    def set(self, ref, data, merge=False):
        ref.data = {**(ref.data or {}), **data} if merge else dict(data)

    def update(self, ref, data):
        ref.data.update(data)

class WriterTests(unittest.TestCase):
    def setUp(self):
        self.start = int(time.time()) - 60
        self.ref = Ref({
            "app": "noah-ai-writer",
            "plan": "pro",
            "priceId": "price_1UrV2xPE4wCsfg73GYyUFa8F",
            "stripeSubscriptionId": "sub_test",
            "subscriptionStatus": "active",
            "currentPeriodStart": self.start,
            "currentPeriodEnd": self.start + 86400
        })
        self.tx = Transaction()

    def call(self, action="reserve", key="request-1"):
        return consume(self.tx, self.ref, key, action)

    def test_plan_limits(self):
        expected = {"pro": 150, "business": 500, "premium": 999999}
        for price, plan in env["WRITER_PRICE_MAP"].items():
            self.setUp()
            self.ref.data.update(priceId=price, plan=plan["plan"])
            self.assertEqual(self.call()["limit"], expected[plan["plan"]])

    def test_deduction(self):
        self.assertEqual(self.call()["remaining"], 149)

    def test_duplicate_reservation(self):
        self.call()
        self.assertEqual(self.call()["remaining"], 149)

    def test_refund(self):
        self.call()
        self.call("refund")
        self.call("refund")
        self.assertEqual(self.ref.data["writerCreditsUsed"], 0)

    def test_commit(self):
        self.call()
        self.call("commit")
        with self.assertRaises(HTTPException):
            self.call("refund")
        self.assertEqual(self.ref.data["writerCreditsUsed"], 1)

    def test_exhausted(self):
        self.ref.data.update(
            writerCreditPeriod=self.start,
            writerCreditsUsed=150
        )
        with self.assertRaises(HTTPException) as e:
            self.call()
        self.assertEqual(e.exception.status_code, 402)

    def test_resume_rejected(self):
        self.ref.data["app"] = "noah-resume"
        with self.assertRaises(HTTPException) as e:
            self.call()
        self.assertEqual(e.exception.status_code, 403)

    def test_inactive_rejected(self):
        self.ref.data["subscriptionStatus"] = "inactive"
        with self.assertRaises(HTTPException):
            self.call()

    def test_renewal(self):
        self.ref.data.update(
            writerCreditPeriod=self.start - 86400,
            writerCreditsUsed=150
        )
        self.assertEqual(self.call()["remaining"], 149)

    def test_wrong_price(self):
        self.ref.data["priceId"] = "price_invalid"
        with self.assertRaises(HTTPException):
            self.call()


class FreeWriterTests(unittest.TestCase):
    def setUp(self):
        self.ref = Ref({})
        self.tx = Transaction()

    def call(self, action="reserve", key="free-1"):
        return consume(self.tx, self.ref, key, action)

    def test_free_allowance(self):
        for i in range(5):
            result = self.call(key=f"free-{i}")
            self.assertEqual(result["remaining"], 4-i)

        with self.assertRaises(HTTPException) as e:
            self.call(key="free-extra")
        self.assertEqual(e.exception.status_code, 402)

    def test_free_duplicate(self):
        self.call()
        self.assertEqual(self.call()["remaining"], 4)

    def test_free_refund(self):
        self.call()
        self.call("refund")
        self.call("refund")
        self.assertEqual(self.ref.data["writerFreeCreditsUsed"], 0)

    def test_free_renewal(self):
        self.ref.data = {
            "writerFreeCreditDay": int(time.time()) // 86400 - 1,
            "writerFreeCreditsUsed": 5
        }
        self.assertEqual(self.call()["remaining"], 4)

    def test_deleted_account(self):
        self.ref.data = {"accountDeleted": True}
        with self.assertRaises(HTTPException):
            self.call()

    def test_pending_checkout(self):
        self.ref.data = {"checkoutReservation": True}
        with self.assertRaises(HTTPException):
            self.call()

    def test_separate_paid_credits(self):
        self.ref.data = {"writerCreditsUsed": 100}
        self.call()
        self.call("refund")
        self.assertEqual(self.ref.data["writerCreditsUsed"], 100)

    def test_free_commit(self):
        self.call()
        self.call("commit")
        with self.assertRaises(HTTPException):
            self.call("refund")


if __name__ == "__main__":
    unittest.main(verbosity=2)
