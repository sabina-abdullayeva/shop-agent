"""Клиент к OpenAI-совместимому API: таймаут, темп запросов, повторы временных ошибок."""
import json
import os
import threading
import time
import urllib.error
import urllib.request

ATTEMPTS = 5


class LLM:
    def __init__(self):
        missing = [v for v in ("LLM_BASE_URL", "LLM_MODEL") if not os.environ.get(v)]
        if missing:
            raise SystemExit(f"Не заданы переменные окружения: {', '.join(missing)} (см. README)")
        self.url = os.environ["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
        self.model = os.environ["LLM_MODEL"]
        self.key = os.environ.get("LLM_API_KEY", "EMPTY")
        self.timeout = float(os.environ.get("LLM_TIMEOUT", "60"))
        # Отключение рассуждений у Qwen на vLLM; другие провайдеры этот параметр могут не принять
        self.no_thinking = os.environ.get("LLM_NO_THINKING") == "1"
        # Темп общий для всех потоков: сервер курса отвечает 429, если спрашивать слишком часто
        rpm = float(os.environ.get("LLM_RPM", "0"))
        self.interval = 60 / rpm if rpm else 0
        self.lock, self.next_at = threading.Lock(), 0.0

    def wait_turn(self):
        with self.lock:
            start = max(time.time(), self.next_at)
            self.next_at = start + self.interval
        time.sleep(max(0, start - time.time()))

    def pause_all(self, seconds):
        with self.lock:
            self.next_at = max(self.next_at, time.time() + seconds)

    def chat(self, messages, tools=None):
        """Возвращает (сообщение, токены запроса и ответа, секунды удачного запроса без ожиданий)."""
        body = {"model": self.model, "messages": messages}
        if tools:
            body["tools"] = tools
        if self.no_thinking:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        for attempt in range(ATTEMPTS):
            self.wait_turn()
            started = time.time()
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    data = json.load(response)
                return data["choices"][0]["message"], data["usage"]["total_tokens"], time.time() - started
            except urllib.error.HTTPError as error:
                # 4xx, кроме 429, повторять бессмысленно: запрос неправильный
                if (error.code != 429 and error.code < 500) or attempt == ATTEMPTS - 1:
                    raise RuntimeError(f"HTTP {error.code}: {error.read()[:300]!r}") from error
                if error.code == 429:
                    after = error.headers.get("Retry-After") or ""
                    self.pause_all(int(after) if after.isdigit() else 5 * 2 ** attempt)
                    continue
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt == ATTEMPTS - 1:
                    raise RuntimeError(f"модель недоступна: {error}") from error
            time.sleep(2 ** attempt)
