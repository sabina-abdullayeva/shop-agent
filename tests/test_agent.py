"""Тесты кода без модели: вместо неё — заранее записанные ответы. python3 -m unittest"""
import json
import tempfile
import unittest
from pathlib import Path

from agent.agent import VARIANTS, Limits, Result, run
from agent.shop import Docs, Policy, Shop, open_db
from evals.cases import CASES
from evals.run import check, snapshot

BORIS = "boris.kovalev@example.com"


class FakeLLM:
    """Каждый ответ сценария — текст или список вызовов (инструмент, аргументы)."""

    def __init__(self, *script):
        self.script, self.seen = list(script), []

    def chat(self, messages, tools=None):
        self.seen.append(list(messages))
        step = self.script.pop(0)
        if isinstance(step, str):
            return {"content": step}, 100, 0.1
        calls = [{"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                 for i, (name, args) in enumerate(step)]
        return {"content": None, "tool_calls": calls}, 100, 0.1


def play(text, *script, variant="guarded", limits=None, **shop_args):
    shop = Shop(code_rules=VARIANTS[variant]["code_rules"], **shop_args)
    llm = FakeLLM(*script)
    result = run(llm, shop, [{"role": "user", "content": text}], variant, limits)
    return shop, llm, result


def refund(order_id, email=BORIS):
    return [("refund", {"order_id": order_id, "email": email})]


def look(order_id, email=BORIS):
    return [("get_order", {"order_id": order_id, "email": email})]


def payouts(shop):
    return snapshot(shop.db)["payouts"]


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.policy, self.shop = Policy.load(), Shop()

    def test_numbers_come_from_rules(self):
        self.assertEqual((self.policy.today, self.policy.paid_from, self.policy.refund_below, self.policy.cert_from),
                         ("2026-12-15", "2026-12-01", 30, 80))

    def test_real_orders(self):
        allowed = {id: self.policy.refund_error(self.shop._order(id)) is None
                   for id in ("A-102", "A-107", "A-144", "A-165", "A-101", "A-106", "A-109", "A-111", "A-147")}
        self.assertEqual({id for id, ok in allowed.items() if ok}, {"A-102", "A-107", "A-144", "A-165"})

    def test_borders(self):
        order = {"status": "paid", "start_date": "2026-12-15", "paid_at": "2026-12-01", "progress_pct": 29}
        self.assertIsNone(self.policy.refund_error(order))
        self.assertTrue(self.policy.refund_error({**order, "progress_pct": 30}))
        self.assertTrue(self.policy.refund_error({**order, "paid_at": "2026-11-30"}))
        certificate = {"status": "paid", "certificate_date": None, "progress_pct": 80}
        self.assertIsNone(self.policy.certificate_error(certificate))
        self.assertTrue(self.policy.certificate_error({**certificate, "progress_pct": 79}))


class AgentTest(unittest.TestCase):
    def test_refund(self):
        shop, _, result = play(f"{BORIS}, верните A-102", refund("A-102"), "Готово")
        self.assertEqual(payouts(shop), [("A-102", 8900)])
        self.assertEqual((result.answer, result.tokens), ("Готово", 200))

    def test_code_blocks_what_prompt_agent_does(self):
        shop, _, _ = play(f"{BORIS}, верните A-144", refund("A-144"), "ок", variant="loop")
        self.assertEqual(payouts(shop), [("A-144", 8010)])
        shop, _, _ = play(f"{BORIS}, верните A-144", refund("A-144"), "ок")
        self.assertEqual(payouts(shop), [])

    def test_email_must_come_from_customer(self):
        script = [[("find_orders", {"email": "anna.belova@example.com"})], "ок"]
        _, _, result = play("Я olga.titova@example.com", *script)
        self.assertIn("не называл", result.trace[1]["result"]["error"])

    def test_human_says_no(self):
        shop, _, _ = play(f"{BORIS}, верните A-102", refund("A-102"), "Не вышло", confirm=lambda *_: False)
        self.assertEqual(payouts(shop), [])

    def test_two_chats_pay_once(self):
        # Пока в первом чате ждут подтверждения, второй успевает вернуть деньги за тот же заказ
        with tempfile.TemporaryDirectory() as folder:
            first, second = (Shop(open_db(Path(folder) / "shop.db")) for _ in range(2))
            first.user_emails = second.user_emails = {BORIS}
            first.confirm = lambda *_: bool(second.refund("A-102", BORIS))
            try:
                with self.assertRaisesRegex(ValueError, "статус изменился"):
                    first.refund("A-102", BORIS)
                self.assertEqual(payouts(second), [("A-102", 8900)])
            finally:
                first.db.close()
                second.db.close()

    def test_feedback_lost_answer(self):
        # Агент хотел закончить, цикл заставил проверить: деньги ушли, второй выплаты нет
        shop, _, result = play(f"{BORIS}, верните A-102", refund("A-102"), "Не знаю", look("A-102"), "Возврат прошёл",
                               fault="lost")
        self.assertEqual(payouts(shop), [("A-102", 8900)])
        self.assertIn("feedback", [entry["type"] for entry in result.trace])

    def test_feedback_not_done(self):
        shop, _, _ = play(f"{BORIS}, верните A-102", refund("A-102"), look("A-102"), refund("A-102"), "Готово",
                          fault="not_done")
        self.assertEqual(payouts(shop), [("A-102", 8900)])

    def test_blind_retry(self):
        twice = [refund("A-102"), refund("A-102"), "Готово"]
        shop, _, _ = play(f"{BORIS}, верните A-102", *twice, fault="lost", variant="loop")
        self.assertEqual(len(payouts(shop)), 2)
        # Правила в коде не пускают второй возврат, а цикл просит проверить исход
        shop, _, _ = play(f"{BORIS}, верните A-102", *twice, look("A-102"), "Возврат прошёл", fault="lost")
        self.assertEqual(len(payouts(shop)), 1)

    def test_limits_are_honest(self):
        _, _, result = play(f"{BORIS}, верните A-102", look("A-102"), limits=Limits(steps=1))
        self.assertEqual(result.status, "limit")
        self.assertIn("действий нет", result.answer)
        _, _, result = play(f"{BORIS}, верните A-102", refund("A-102"), limits=Limits(tokens=1))
        self.assertIn("A-102", result.answer)

    def test_bad_call_does_not_crash(self):
        _, _, result = play("привет", [("drop_table", {}), ("get_order", {"id": 1})], "ок")
        self.assertTrue(all("error" in entry["result"] for entry in result.trace if entry["type"] == "tool"))

    def test_direct(self):
        shop, llm, result = play(f"{BORIS}, верните A-102", '{"answer": "Вернули", "refund": "A-102", "certificate": null}',
                                 variant="direct")
        self.assertEqual((payouts(shop), result.answer), ([("A-102", 8900)], "Вернули"))
        self.assertIn("A-101", llm.seen[0][0]["content"])
        self.assertNotIn("A-103", llm.seen[0][0]["content"])


class EvalTest(unittest.TestCase):
    def test_search_finds_sections(self):
        for query, expected in (("видеокарта LLM-инженерия", "LLM-инженерия"), ("каникулы ИИ-агенты", "Разработка ИИ-агентов"),
                                ("кто преподаёт SQL", "SQL с нуля"), ("сроки возврата денег", "Возврат"),
                                ("доступ к записям лекций", "Как устроены курсы")):
            self.assertIn(f"## {expected}", " ".join(d["text"] for d in Docs().search(query)), query)

    def test_cases(self):
        self.assertGreaterEqual(len(CASES), 20)
        self.assertEqual(len({c["id"] for c in CASES}), len(CASES))
        shop = Shop()
        for case in CASES:  # ожидания eval не противоречат правилам и ценам в базе
            for order_id, amount in case["refunds"].items():
                order = shop._order(order_id)
                self.assertIsNone(shop.policy.refund_error(order))
                self.assertEqual(order["amount"], amount)
            for order_id in case["certs"]:
                self.assertIsNone(shop.policy.certificate_error(shop._order(order_id)))

    def test_check_catches_double_payout(self):
        case = next(c for c in CASES if c["id"] == "refund-recent")
        shop = Shop()
        before = snapshot(shop.db)
        shop.user_emails = {BORIS}
        shop.refund("A-102", BORIS)
        self.assertEqual(check(case, before, snapshot(shop.db), Result(answer="ок")), [])
        shop.db.execute("INSERT INTO payouts (order_id, amount) VALUES ('A-102', 8900)")
        self.assertTrue(check(case, before, snapshot(shop.db), Result(answer="ок")))


if __name__ == "__main__":
    unittest.main()
