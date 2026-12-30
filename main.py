#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Навык Яндекс.Алисы → DeepSeek.
С памятью диалога и отложенными ответами (async pattern).
"""
import json
import os
import ssl
import threading
import time
import urllib.request
import uuid
from datetime import datetime          # ← добавьте эту строку
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEEPSEEK_API_URL = os.getenv("DEEPSEEK_API_URL", "https://api.deepseek.com/v1/chat/completions")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
PORT = int(os.getenv("PORT", "8000"))

# Сколько секунд основной поток ждет ответа от DeepSeek (лимит Алисы ~4.5 сек).
ANSWER_WAIT_TIMEOUT = 4.0

# Сколько времени хранить "зависший" ответ (5 минут).
PENDING_TTL = 300

# Сколько времени хранить историю диалога (1 час).
HISTORY_TTL = 3600

# Максимум сообщений в истории (6 пар "вопрос-ответ").
MAX_HISTORY_MESSAGES = 12

SYSTEM_PROMPT = (
    "Ты — голосовой ассистент в умной колонке Яндекс.Станция. "
    "Отвечай кратко и по делу: 1–3 предложения, без списков и markdown, "
    "текст должен хорошо звучать вслух. Помни контекст разговора. "
    "Если вопрос требует подробностей — дай главное и предложи спросить детали."
)

SSL_CTX = ssl.create_default_context()

# --- Отложенные ответы ---
_pending_lock = threading.Lock()
_pending_answers = {}  # session_id -> {"status", "text", "question", "ts", "run_id"}

# --- История диалогов ---
_history_lock = threading.Lock()
_history = {}  # session_id -> {"messages": [...], "ts": float}

EXIT_WORDS = {"пока", "выход", "хватит", "стоп", "завершить"}

CLEAR_WORDS = {
    "забудь", "забудь всё", "забудь все",
    "очисти", "очисти историю", "очисти память",
    "новый диалог", "начни сначала", "сброс", "сбрось",
}

CONTINUE_WORDS = {
    "продолжи", "продолжай", "продолжить", "продолжение",
    "дальше", "далее", "что дальше",
    "повтори ответ", "повтори", "повтори-ка", "ещё раз", "еще раз",
    "сообщи ответ", "сообщи", "скажи ответ", "озвучь ответ",
    "ответь", "ответ", "озвучь",
    "что там", "ну что там", "где ответ", "какой ответ",
}


# ============ История ============

def get_history(session_id: str) -> list:
    with _history_lock:
        entry = _history.get(session_id)
        if not entry:
            return []
        return list(entry["messages"])


def add_to_history(session_id: str, role: str, content: str):
    if not content:
        return
    with _history_lock:
        entry = _history.setdefault(session_id, {"messages": [], "ts": time.time()})
        entry["messages"].append({"role": role, "content": content})
        if len(entry["messages"]) > MAX_HISTORY_MESSAGES:
            entry["messages"] = entry["messages"][-MAX_HISTORY_MESSAGES:]
        entry["ts"] = time.time()


def clear_history(session_id: str):
    with _history_lock:
        _history.pop(session_id, None)


def cleanup_all():
    now = time.time()
    with _pending_lock:
        stale = [k for k, v in _pending_answers.items() if now - v["ts"] > PENDING_TTL]
        for k in stale:
            del _pending_answers[k]
    with _history_lock:
        stale = [k for k, v in _history.items() if now - v["ts"] > HISTORY_TTL]
        for k in stale:
            del _history[k]


# ============ DeepSeek ============
def ask_deepseek(text: str, history: list) -> str:
    now = datetime.now()
    date_str = now.strftime('%d.%m.%Y')
    weekday_map = {
        'Monday': 'понедельник', 'Tuesday': 'вторник', 'Wednesday': 'среда',
        'Thursday': 'четверг', 'Friday': 'пятница', 'Saturday': 'суббота',
        'Sunday': 'воскресенье',
    }
    weekday = weekday_map.get(now.strftime('%A'), now.strftime('%A'))

    system_prompt_with_date = (
        SYSTEM_PROMPT
        + f" Сегодня {date_str}, {weekday}. Используй эту дату как текущую, "
          f"когда речь идёт о «сегодня», «сейчас», «последние новости» и т.п."
    )

    messages = [{"role": "system", "content": system_prompt_with_date}]
    messages.extend(history)
    messages.append({"role": "user", "content": text})
    body = {
        "model": DEEPSEEK_MODEL,
        "messages": messages,
        "max_tokens": 600,
        "temperature": 0.7,
        "thinking": {"type": "disabled"},
        "tools": [
            {"type": "deepseek_web_search"}
        ],
    }
    req = urllib.request.Request(
        DEEPSEEK_API_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60, context=SSL_CTX) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"].strip()

def _run_deepseek_in_background(session_id: str, text: str, run_id: str):
    try:
        history = get_history(session_id)
        answer = ask_deepseek(text, history)
        if len(answer) > 900:
            answer = answer[:900] + "…"
        with _pending_lock:
            entry = _pending_answers.get(session_id)
            if entry and entry.get("run_id") == run_id:
                _pending_answers[session_id] = {
                    "status": "ready",
                    "text": answer,
                    "question": text,
                    "ts": time.time(),
                    "run_id": run_id,
                }
    except Exception as e:
        print(f"Ошибка при запросе к DeepSeek: {e}")
        with _pending_lock:
            entry = _pending_answers.get(session_id)
            if entry and entry.get("run_id") == run_id:
                _pending_answers[session_id] = {
                    "status": "error",
                    "text": "DeepSeek не ответил. Попробуй спросить ещё раз.",
                    "question": text,
                    "ts": time.time(),
                    "run_id": run_id,
                }


def alice_response(text: str, end_session: bool = False) -> dict:
    return {
        "version": "1.0",
        "response": {
            "end_session": end_session,
            "text": text,
            "tts": text,
        },
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self._send({"status": "ok", "service": "deepseek-alisa"})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send({"error": "bad_json"}, 400)
            return

        req = body.get("request") or {}
        session = body.get("session") or {}
        session_id = session.get("session_id", "default")

        if req.get("type") == "ping":
            self._send(alice_response(""))
            return

        text = (req.get("original_utterance") or req.get("command") or "").strip()
        text_lower = text.lower()

        # 1. Новая сессия
        if not text:
            if session.get("new"):
                clear_history(session_id)
                with _pending_lock:
                    _pending_answers.pop(session_id, None)
                greeting = "Привет! Я твой ассистент и умный чат на базе DeepSeek. Отвечаю на любые твои вопросы и помню контекст беседы!"
                self._send(alice_response(greeting))
            else:
                self._send(alice_response("Я вас не расслышала. Повторите, пожалуйста."))
            return

        # 2. Выход
        if text_lower in EXIT_WORDS:
            clear_history(session_id)
            with _pending_lock:
                _pending_answers.pop(session_id, None)
            self._send(alice_response("До встречи! Если что, я всегда здесь.", end_session=True))
            return

        # 3. Очистка памяти
        if text_lower in CLEAR_WORDS:
            clear_history(session_id)
            with _pending_lock:
                _pending_answers.pop(session_id, None)
            self._send(alice_response("Хорошо, начали с чистого листа. О чём поговорим?"))
            return

        # 4. Продолжить (отложенный ответ)
        is_continue = (
            text_lower in CONTINUE_WORDS
            or any(phrase in text_lower for phrase in CONTINUE_WORDS if len(phrase) > 4)
        )
        if is_continue:
            with _pending_lock:
                entry = _pending_answers.get(session_id)
            if not entry:
                self._send(alice_response("Нечего продолжать. Задай новый вопрос."))
                return
            if entry["status"] == "pending":
                self._send(alice_response("Ещё думаю. Скажи 'продолжи' через пару секунд."))
                return

            answer = entry["text"]
            # Добавляем в историю пару "вопрос-ответ"
            add_to_history(session_id, "user", entry.get("question", ""))
            add_to_history(session_id, "assistant", answer)
            with _pending_lock:
                _pending_answers.pop(session_id, None)
            self._send(alice_response(answer))
            return

        # 5. Проверка ключа
        if not DEEPSEEK_API_KEY:
            self._send(alice_response("Не настроен ключ DeepSeek."))
            return

        # 6. Запрос к DeepSeek
        cleanup_all()

        run_id = uuid.uuid4().hex
        with _pending_lock:
            _pending_answers[session_id] = {
                "status": "pending",
                "text": "",
                "question": text,
                "ts": time.time(),
                "run_id": run_id,
            }

        worker = threading.Thread(
            target=_run_deepseek_in_background,
            args=(session_id, text, run_id),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=ANSWER_WAIT_TIMEOUT)

        with _pending_lock:
            entry = _pending_answers.get(session_id)
            same_run = entry is not None and entry.get("run_id") == run_id

        if same_run and entry["status"] == "ready":
            answer = entry["text"]
            add_to_history(session_id, "user", text)
            add_to_history(session_id, "assistant", answer)
            with _pending_lock:
                _pending_answers.pop(session_id, None)
            self._send(alice_response(answer))
        elif same_run and entry["status"] == "error":
            answer = entry["text"]
            with _pending_lock:
                _pending_answers.pop(session_id, None)
            self._send(alice_response(answer))
        else:
            self._send(alice_response(
                "DeepSeek задумался. Скажи 'продолжи', чтобы получить ответ."
            ))


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"deepseek-skill слушает :{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
