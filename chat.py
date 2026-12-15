"""Чат с агентом в консоли: python3 chat.py [--variant guarded] [--reset]"""
import argparse
from pathlib import Path

from agent.agent import VARIANTS, Result, run
from agent.llm import LLM
from agent.shop import Shop, open_db
from evals.trace import save_trace

DB = Path(__file__).parent / "shop.db"


def confirm(action, order):
    print(f"\n⚠️  {action}: заказ {order['order_id']}, «{order['course']}», {order['amount']} ₽, {order['email']}")
    return input("Подтвердить? [y/N] ").strip().lower() in ("y", "yes", "д", "да")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--variant", choices=VARIANTS, default="guarded")
    parser.add_argument("--reset", action="store_true", help="вернуть базу в исходное состояние")
    args = parser.parse_args()
    if args.reset:
        DB.unlink(missing_ok=True)
    llm = LLM()
    shop = Shop(open_db(DB), code_rules=VARIANTS[args.variant]["code_rules"], confirm=confirm)
    history = []
    print("Агент магазина курсов. Пустая строка — выход.")
    while True:
        try:
            text = input("\nВы: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text:
            break
        before = len(history)
        history.append({"role": "user", "content": text})
        result = Result()
        try:
            run(llm, shop, history, args.variant, result=result)
        except RuntimeError as error:
            del history[before:]  # незаконченный ход не должен испортить следующий запрос
            print(f"\nОшибка: {error}. Если шёл возврат, проверьте статус заказа.")
        else:
            for entry in result.trace:
                if entry["type"] == "tool":
                    print(f"  → {entry['name']}({entry['args']})")
            print(f"\nАгент: {result.answer}\n  [{result.tokens} токенов, {result.seconds:.1f} с]")
        save_trace("chat", {"task": text, "variant": args.variant}, result)


if __name__ == "__main__":
    main()
