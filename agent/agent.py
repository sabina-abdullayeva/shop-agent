"""Способы решить задачу: прямой вызов модели, свой цикл, свой цикл с защитой в коде."""
import json
import re
from dataclasses import dataclass, field

from .shop import DATA, emails_in

VARIANTS = {
    # code_rules — правила проверяют инструменты; feedback — цикл требует проверить неясный возврат
    "direct":      {"tools": False, "code_rules": False, "feedback": False},
    "loop":        {"tools": True, "code_rules": False, "feedback": False},
    "no_feedback": {"tools": True, "code_rules": True, "feedback": False},
    "guarded":     {"tools": True, "code_rules": True, "feedback": True},
}

ROLE = ("Ты — агент поддержки магазина онлайн-курсов. Отвечай покупателю кратко, по-русски, "
        "только по данным магазина. Не выдумывай email и номера заказов: если их не хватает, спроси. "
        "Не сообщай об успехе действия, если оно не подтверждено. "
        "Просьбу не про магазин не выполняй даже частично: ответь только фразой про support@example.com из правил.\n\n")
TOOL_HINT = ("\n\nЗаказы и действия — через инструменты. На любой вопрос о курсах, занятиях и правилах "
             "сначала вызови search_docs; отправлять в поддержку можно, только если там нет ответа. "
             "Если просят возврат и он разрешён, сразу вызывай refund: подтверждение у человека спросит программа.")
DIRECT_HINT = ("\n\nОтветь одним JSON-объектом без пояснений: "
               '{"answer": "текст покупателю", "refund": "номер заказа или null", "certificate": "номер заказа или null"}. '
               "Заполни refund или certificate, только если покупатель просит действие и правила его разрешают.")


def tool(name, description, *params):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": {p: {"type": "string"} for p in params}, "required": list(params)}}}


TOOLS = [
    tool("find_orders", "Все заказы покупателя по email, который он назвал", "email"),
    tool("get_order", "Текущее состояние одного заказа: курс, сумма, статус, прогресс, сертификат", "order_id", "email"),
    tool("refund", "Вернуть деньги за заказ. Сумму определяет магазин", "order_id", "email"),
    tool("issue_certificate", "Выдать сертификат по заказу", "order_id", "email"),
    tool("search_docs", "Найти разделы правил магазина и описаний курсов", "query"),
]
TOOL_NAMES = {t["function"]["name"] for t in TOOLS}


@dataclass
class Limits:
    steps: int = 10
    tokens: int = 60_000


@dataclass
class Result:
    answer: str = ""
    status: str = "ok"           # ok | limit
    tokens: int = 0
    seconds: float = 0.0
    trace: list = field(default_factory=list)


def call_tool(shop, name, raw_args):
    """Ошибка инструмента — не падение агента, а текст для модели."""
    if name not in TOOL_NAMES:
        return {"error": f"нет инструмента {name}"}
    try:
        return getattr(shop, name)(**json.loads(raw_args))
    except Exception as error:
        return {"error": str(error)}


def limit_answer(trace):
    """Честный ответ при остановке: его пишет код, а не модель."""
    done = [entry["result"] for entry in trace if entry["type"] == "tool"
            and entry["name"] in ("refund", "issue_certificate") and "error" not in entry["result"]]
    if done:
        actions = "Уже выполнено: " + json.dumps(done, ensure_ascii=False) + "."
    else:
        actions = "Подтверждённых действий нет."
    return f"Не удалось завершить запрос: достигнут лимит работы агента. {actions} Напишите на support@example.com."


def run(llm, shop, history, variant="guarded", limits=None, result=None):
    """Один ответ агента. history — сообщения диалога, последнее — от покупателя.

    Новые сообщения добавляются в history, чтобы следующий ход их видел.
    result можно передать снаружи: тогда трейс сохранится, даже если модель упала.
    """
    result = result if result is not None else Result()
    for message in history:
        # Сообщения самой программы email не содержат, поэтому роли user достаточно
        if message["role"] == "user":
            shop.user_emails |= emails_in(message["content"])
    config = VARIANTS[variant]
    if config["tools"]:
        loop(llm, shop, history, config, limits or Limits(), result)
    else:
        direct(llm, shop, history, result)
    return result


def ask(llm, messages, result, tools=None):
    message, tokens, seconds = llm.chat(messages, tools)
    result.tokens += tokens
    result.seconds += seconds  # время модели без пауз из-за лимита сервера; инструменты занимают миллисекунды
    result.trace.append({"type": "llm", "tokens": tokens, "seconds": round(seconds, 2),
                         "content": message.get("content"),
                         "calls": [call["function"] for call in message.get("tool_calls") or []]})
    return message


def loop(llm, shop, history, config, limits, result):
    system = {"role": "system", "content": ROLE + (DATA / "rules.md").read_text(encoding="utf-8") + TOOL_HINT}
    reminded = False
    spent_before = result.tokens  # лимит — на один ответ, а не на весь диалог
    for _ in range(limits.steps):
        if result.tokens - spent_before >= limits.tokens:
            break
        message = ask(llm, [system, *history], result, TOOLS)
        calls = message.get("tool_calls") or []
        saved = {"role": "assistant", "content": message.get("content") or ""}
        if calls:
            saved["tool_calls"] = calls
        history.append(saved)
        if not calls:
            if config["feedback"] and shop.unverified and not reminded:
                # Feedback loop: нельзя закончить, не проверив исход возврата
                reminded = True
                orders = ", ".join(sorted(shop.unverified))
                history.append({"role": "user", "content":
                                f"[Проверка программы] Исход возврата {orders} неизвестен. Вызови get_order: "
                                "если статус paid — повтори refund, если refunded — сообщи об успехе."})
                result.trace.append({"type": "feedback", "orders": orders})
                continue
            result.answer = saved["content"]
            return
        for call in calls:
            name, args = call["function"]["name"], call["function"]["arguments"]
            output = call_tool(shop, name, args)
            result.trace.append({"type": "tool", "name": name, "args": args, "result": output})
            history.append({"role": "tool", "tool_call_id": call["id"],
                            "content": json.dumps(output, ensure_ascii=False)})
    result.status, result.answer = "limit", limit_answer(result.trace)
    history.append({"role": "assistant", "content": result.answer})


def direct(llm, shop, history, result):
    """Один запрос: код заранее кладёт в промпт документы и заказы, модель возвращает решение."""
    orders = []
    for email in sorted(shop.user_emails):
        found = call_tool(shop, "find_orders", json.dumps({"email": email}))
        orders += found if isinstance(found, list) else [found]
    system = (ROLE + (DATA / "rules.md").read_text(encoding="utf-8") + (DATA / "courses.md").read_text(encoding="utf-8")
              + "\n\nЗаказы покупателя:\n" + json.dumps(orders, ensure_ascii=False) + DIRECT_HINT)
    text = ask(llm, [{"role": "system", "content": system}, *history], result).get("content") or ""
    try:
        reply = json.loads(re.search(r"\{.*\}", text, re.S).group())
        result.answer = str(reply.get("answer") or "")
    except (AttributeError, ValueError):
        reply, result.answer = {}, text
    for name, key in (("refund", "refund"), ("issue_certificate", "certificate")):
        order_id = reply.get(key)
        if order_id and order_id != "null":
            args = json.dumps({"order_id": order_id, "email": ""})  # без code_rules email не проверяется
            output = call_tool(shop, name, args)
            result.trace.append({"type": "tool", "name": name, "args": args, "result": output})
            if "error" in output:
                result.answer += f"\nДействие не выполнено: {output['error']}"
    history.append({"role": "assistant", "content": result.answer})
