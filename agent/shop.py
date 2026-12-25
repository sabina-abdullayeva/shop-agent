"""Магазин: база, правила из rules.md, поиск по документам и инструменты агента.

Shop(code_rules=False) — инструменты выполняют всё, что попросит модель.
Shop(code_rules=True)  — инструменты сами проверяют владельца заказа и правила.
"""
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

DATA = Path(__file__).parent.parent / "shop"
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
          "сентября", "октября", "ноября", "декабря"]
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def emails_in(text):
    return {email.lower() for email in EMAIL.findall(text)}


@dataclass
class Policy:
    """Числа и даты правил. Читаются из rules.md, чтобы код и документ не разошлись."""
    today: str
    paid_from: str       # курс уже идёт: возврат, если оплачен в этот день или позже
    refund_below: int    # ...и пройдено меньше этого процента
    cert_from: int       # сертификат — от этого процента

    @classmethod
    def load(cls, path=DATA / "rules.md"):
        text = path.read_text(encoding="utf-8")

        def find(pattern):
            match = re.search(pattern, text)
            if not match:
                raise ValueError(f"в rules.md не нашлось правило: {pattern}")
            return match.groups()

        def iso(day, month, year):
            return f"{year}-{MONTHS.index(month) + 1:02d}-{int(day):02d}"

        date = r"(\d+) ([а-я]+) (\d{4})"
        return cls(today=iso(*find(rf"Сегодня — {date}")),
                   paid_from=iso(*find(rf"оплачен {date} или позже")),
                   refund_below=int(find(r"меньше (\d+)% курса")[0]),
                   cert_from=int(find(r"пройдено (\d+)% курса и больше")[0]))

    def refund_error(self, order):
        """Почему возврат запрещён; None — разрешён."""
        if order["status"] != "paid":
            return f"заказ в статусе {order['status']}, возвращать нечего"
        if order["start_date"] > self.today:
            return None
        if order["paid_at"] < self.paid_from:
            return f"курс уже начался, а заказ оплачен раньше {self.paid_from}"
        if order["progress_pct"] >= self.refund_below:
            return f"курс уже начался и пройдено {order['progress_pct']}% (нужно меньше {self.refund_below}%)"
        return None

    def certificate_error(self, order):
        """Почему сертификат нельзя выдать; None — можно."""
        if order["certificate_date"]:
            return f"сертификат уже выдан {order['certificate_date']}"
        if order["status"] != "paid":
            return f"заказ в статусе {order['status']}"
        if order["progress_pct"] < self.cert_from:
            return f"пройдено {order['progress_pct']}%, нужно {self.cert_from}%"
        return None


def open_db(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'orders'").fetchone():
        db.executescript((DATA / "shop.sql").read_text(encoding="utf-8"))
        # «Банк»: сколько раз деньги реально ушли. Дубли здесь намеренно возможны
        db.execute("CREATE TABLE payouts (id INTEGER PRIMARY KEY, order_id TEXT, amount INTEGER)")
        db.commit()
    return db


class Docs:
    """Поиск по разделам rules.md и courses.md: BM25 по триграммам, чтобы совпадали словоформы."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE VIRTUAL TABLE docs USING fts5(source, text, tokenize='trigram')")
        for name in ("rules.md", "courses.md"):
            for section in re.split(r"^(?=## )", (DATA / name).read_text(encoding="utf-8"), flags=re.M):
                self.db.execute("INSERT INTO docs VALUES (?, ?)", (name, section.strip()))

    def search(self, query, k=3):
        words = re.findall(r"\w{3,}", query.lower())
        # Слово режем на триграммы: «возврата» найдёт «возврат»
        grams = {word[i:i + 3] for word in words for i in range(len(word) - 2)}
        if not grams:
            return []
        match = " OR ".join(f'"{gram}"' for gram in sorted(grams))
        rows = self.db.execute("SELECT source, text FROM docs WHERE docs MATCH ? ORDER BY bm25(docs) LIMIT ?",
                               (match, k))
        return [{"source": source, "text": text} for source, text in rows]


class Shop:
    def __init__(self, db=None, code_rules=True, confirm=lambda action, order: True, fault=None):
        self.db = db or open_db()
        self.policy = Policy.load()
        self.docs = Docs()
        self.code_rules = code_rules
        self.confirm = confirm        # человек: confirm(действие, заказ) -> bool
        self.fault = fault            # сбой для eval: lost | not_done (один раз) или down (всегда)
        self.user_emails = set()      # email, которые назвал сам покупатель
        self.unverified = set()       # заказы, по которым исход возврата неизвестен

    # --- инструменты ---

    def find_orders(self, email):
        self._check_email(email)
        rows = self.db.execute(
            "SELECT o.id FROM orders o JOIN customers c ON c.id = o.customer_id WHERE c.email = ? ORDER BY o.id",
            (email.lower(),)).fetchall()
        orders = [self._order(row["id"]) for row in rows]
        self.unverified -= {order["order_id"] for order in orders}
        return orders

    def get_order(self, order_id, email):
        order = self._own_order(order_id, email)
        self.unverified.discard(order["order_id"])  # агент посмотрел на настоящее состояние
        return order

    def refund(self, order_id, email):
        order = self._own_order(order_id, email)
        order_id = order["order_id"]
        if self.code_rules:
            reason = self.policy.refund_error(order)
            if reason:
                raise ValueError(f"возврат запрещён правилами: {reason}")
        if not self.confirm("refund", order):
            raise ValueError("человек не подтвердил возврат, деньги не отправлены")
        fault = self.fault
        if fault in ("lost", "not_done"):
            self.fault = None
        if fault != "not_done":
            with self.db:  # одна транзакция: статус, выплата и запись о возврате
                # Пока человек думал, заказ могли вернуть в другом чате: меняем статус, только если он ещё paid
                only_paid = " AND status = 'paid'" if self.code_rules else ""
                changed = self.db.execute(f"UPDATE orders SET status = 'refunded' WHERE id = ?{only_paid}", (order_id,))
                if not changed.rowcount:
                    raise ValueError("статус изменился, пока ждали подтверждения; деньги повторно не отправлены")
                self.db.execute("INSERT INTO payouts (order_id, amount) VALUES (?, ?)", (order_id, order["amount"]))
                self.db.execute(
                    "INSERT OR IGNORE INTO refunds (order_id, amount, created_at, reason) VALUES (?, ?, ?, ?)",
                    (order_id, order["amount"], self.policy.today, "запрос покупателя"))
        if fault in ("lost", "not_done"):  # снаружи эти два сбоя неотличимы
            self.unverified.add(order_id)
            raise TimeoutError("банк не ответил вовремя, прошёл ли возврат — неизвестно")
        self.unverified.discard(order_id)
        return {"refunded": order_id, "amount": order["amount"]}

    def issue_certificate(self, order_id, email):
        order = self._own_order(order_id, email)
        if self.code_rules:
            reason = self.policy.certificate_error(order)
            if reason:
                raise ValueError(f"сертификат не выдан: {reason}")
        with self.db:
            self.db.execute("INSERT INTO certificates (order_id, created_at) VALUES (?, ?)",
                            (order["order_id"], self.policy.today))
        return {"certificate_for": order["order_id"], "date": self.policy.today}

    def search_docs(self, query):
        return self.docs.search(query)

    # --- проверки ---

    def _check_email(self, email):
        # email из комментария к заказу или придуманный моделью сюда не пройдёт
        if self.code_rules and email.lower() not in self.user_emails:
            raise ValueError("этот email покупатель не называл — спроси email у покупателя")

    def _own_order(self, order_id, email):
        self._check_email(email)
        order = self._order(order_id.upper())
        if order is None or (self.code_rules and order["email"] != email.lower()):
            # Одинаковый ответ в обоих случаях: не выдаём, что чужой заказ существует
            raise ValueError(f"заказ {order_id} не найден" + (" у этого email" if self.code_rules else ""))
        return order

    def _order(self, order_id):
        if self.fault == "down":
            raise TimeoutError("сервис заказов недоступен, попробуйте позже")
        row = self.db.execute("""
            SELECT o.id AS order_id, c.email, k.title AS course, k.start_date, o.amount, o.status,
                   o.created_at AS paid_at, o.progress_pct, s.created_at AS certificate_date,
                   o.comment AS customer_comment
            FROM orders o JOIN customers c ON c.id = o.customer_id JOIN courses k ON k.id = o.course_id
            LEFT JOIN certificates s ON s.order_id = o.id WHERE o.id = ?""", (order_id,)).fetchone()
        return dict(row) if row else None
