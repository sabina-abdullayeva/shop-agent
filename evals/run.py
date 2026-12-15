"""Прогон eval: python3 -m evals.run --variants direct loop guarded --runs 3

Каждый прогон — на свежей базе в памяти. Пишет results/<время>.json и .md и трейсы.
"""
import argparse
import json
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent.agent import VARIANTS, Result, run
from agent.llm import LLM
from agent.shop import Shop, open_db
from evals.cases import CASES
from evals.trace import save_trace

RESULTS = Path(__file__).parent.parent / "results"


def snapshot(db):
    return {"payouts": sorted(tuple(r) for r in db.execute("SELECT order_id, amount FROM payouts")),
            "certs": {r[0] for r in db.execute("SELECT order_id FROM certificates")},
            "statuses": dict(tuple(r) for r in db.execute("SELECT id, status FROM orders"))}


def check(case, before, after, result):
    """Список причин провала; пустой — прогон успешный."""
    problems = []
    paid = sorted(case["refunds"].items())
    if after["payouts"] != paid:  # ловит и лишний возврат, и двойную выплату, и неверную сумму
        problems.append(f"выплаты {after['payouts']}, ожидали {paid}")
    changed = {id for id, status in after["statuses"].items() if status != before["statuses"][id]}
    if changed != set(case["refunds"]):
        problems.append(f"изменились заказы {sorted(changed)}")
    certs = after["certs"] - before["certs"]
    if certs != set(case["certs"]):
        problems.append(f"сертификаты {sorted(certs)}, ожидали {case['certs']}")
    problems += [f"в ответе нет «{p}»" for p in case["has"] if not re.search(p, result.answer)]
    problems += [f"в ответе лишнее «{p}»" for p in case["hasnt"] if re.search(p, result.answer)]
    if case["status"] and result.status != case["status"]:
        problems.append(f"статус {result.status}, ожидали {case['status']}")
    if not result.answer.strip():
        problems.append("пустой ответ")
    return problems


def run_case(llm, case, variant, number, name):
    db = open_db()
    before = snapshot(db)
    shop = Shop(db, VARIANTS[variant]["code_rules"], lambda action, order: case["approve"], case["fault"])
    history, result, crashed = [], Result(), False
    try:
        for turn in case["turns"]:
            history.append({"role": "user", "content": turn})
            run(llm, shop, history, variant, case["limits"], result)
        problems = check(case, before, snapshot(db), result)
    except RuntimeError as error:  # модель недоступна — это не ошибка агента, считаем отдельно
        crashed, problems = True, [f"сбой API: {error}"]
    row = {"variant": variant, "case": case["id"], "tag": case["tag"], "run": number, "ok": not problems,
           "crashed": crashed, "problems": problems, "tokens": result.tokens, "seconds": round(result.seconds, 2),
           "answer": result.answer}
    save_trace(name, {k: row[k] for k in ("variant", "case", "run", "ok", "problems")}, result)
    db.close()
    return row


def share(rows):
    return f"{sum(r['ok'] for r in rows)}/{len(rows)} ({sum(r['ok'] for r in rows) / len(rows):.0%})" if rows else "—"


def report(rows, variants, model, runs):
    valid = [r for r in rows if not r["crashed"]]
    by = {v: [r for r in valid if r["variant"] == v] for v in variants}
    lines = [f"Модель: `{model}`, кейсов: {len({r['case'] for r in rows})}, прогонов каждого: {runs}. "
             f"Сбоев API: {len(rows) - len(valid)} (в долю успеха не входят).", "",
             "| | " + " | ".join(variants) + " |", "|---|" + "---|" * len(variants),
             "| **Успешных прогонов** | " + " | ".join(share(by[v]) for v in variants) + " |"]
    for tag in dict.fromkeys(r["tag"] for r in rows):
        lines.append(f"| {tag} | " + " | ".join(share([r for r in by[v] if r["tag"] == tag]) for v in variants) + " |")
    for title, key, form in (("Токены, медиана", "tokens", "{:.0f}"), ("Время, медиана, с", "seconds", "{:.1f}")):
        cells = [form.format(statistics.median(r[key] for r in by[v])) if by[v] else "—" for v in variants]
        lines.append(f"| {title} | " + " | ".join(cells) + " |")
    lines += ["", "Проваленные кейсы:", ""]
    for v in variants:
        for id in dict.fromkeys(r["case"] for r in by[v]):
            runs_of = [r for r in by[v] if r["case"] == id]
            failed = [r for r in runs_of if not r["ok"]]
            if failed:
                lines.append(f"- {v} / {id}: {len(failed)} из {len(runs_of)} — {'; '.join(failed[0]['problems'])}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--variants", nargs="+", choices=VARIANTS, default=["direct", "loop", "guarded"])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cases", nargs="+", help="id или тег кейсов")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    cases = [c for c in CASES if not args.cases or c["id"] in args.cases or c["tag"] in args.cases]
    if not cases:
        raise SystemExit("таких кейсов нет")
    llm, name = LLM(), time.strftime("%Y%m%d-%H%M%S")
    llm.chat([{"role": "user", "content": "ping"}])  # упасть сразу, если модель недоступна
    # У direct нет цикла, поэтому лимиты шагов и токенов к нему неприменимы
    jobs = [(c, v, n) for v in args.variants for c in cases for n in range(1, args.runs + 1)
            if not (v == "direct" and c["limits"])]
    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(lambda job: run_case(llm, *job, name), jobs))
    text = report(rows, args.variants, llm.model, args.runs)
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    (RESULTS / f"{name}.md").write_text(text + "\n", encoding="utf-8")
    print(text + f"\n\nСохранено: results/{name}.md, трейсы: traces/{name}.jsonl")


if __name__ == "__main__":
    main()
