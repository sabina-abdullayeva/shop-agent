"""Трейсы: одна строка JSONL — один прогон со всеми шагами."""
import json
import threading
import time
from pathlib import Path

TRACES = Path(__file__).parent.parent / "traces"
LOCK = threading.Lock()


def save_trace(name, info, result):
    TRACES.mkdir(exist_ok=True)
    row = {"time": time.strftime("%Y-%m-%dT%H:%M:%S"), **info, "status": result.status, "answer": result.answer,
           "tokens": result.tokens, "seconds": round(result.seconds, 2), "steps": result.trace}
    with LOCK, open(TRACES / f"{name}.jsonl", "a", encoding="utf-8") as file:
        file.write(json.dumps(row, ensure_ascii=False) + "\n")
