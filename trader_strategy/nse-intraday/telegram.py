"""Sends Telegram messages from a background thread, so a slow network never delays trading.

It only sends. It never reads messages, so nobody can control trading through Telegram.
Test your setup with:  python telegram.py
"""
import json
import os
import queue
import threading
import time
import urllib.error
import urllib.request
import uuid

import cloud


class Telegram:
    def __init__(self, token, chat_id, mode, api="https://api.telegram.org", wait=2):
        self.base, self.chat, self.mode = f"{api}/bot{token}", str(chat_id), mode.upper()
        self.on, self.wait = bool(token and chat_id), wait
        self.queue = queue.Queue()
        if self.on:
            threading.Thread(target=self._work, daemon=True).start()
        else:
            print("Telegram is not set up: messages are only printed here.", flush=True)

    def send(self, text):
        text = f"[{self.mode}] {text}"
        print(text, flush=True)
        if self.on:
            body = json.dumps({"chat_id": self.chat, "text": text}).encode()
            self.queue.put(("sendMessage", body, "application/json"))

    def send_file(self, path):
        if not self.on:
            return
        mark = uuid.uuid4().hex
        body = (f"--{mark}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{self.chat}\r\n"
                f"--{mark}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n"
                f"[{self.mode}] {path.name}\r\n"
                f"--{mark}\r\nContent-Disposition: form-data; name=\"document\"; "
                f"filename=\"{path.name}\"\r\nContent-Type: text/csv\r\n\r\n").encode()
        body += path.read_bytes() + f"\r\n--{mark}--\r\n".encode()
        self.queue.put(("sendDocument", body, f"multipart/form-data; boundary={mark}"))

    def flush(self, seconds=120):
        """Wait for queued messages. Returns False if some are still unsent."""
        end = time.monotonic() + seconds
        while self.on and self.queue.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.05)
        return not self.queue.unfinished_tasks

    def _work(self):
        while True:
            item = self.queue.get()
            delay = self.wait
            while not self._deliver(*item):
                time.sleep(delay)
                delay = min(delay * 2, 60)
            self.queue.task_done()

    def _deliver(self, method, body, kind):
        """True when sent, or when Telegram rejects it for good. The token is never printed."""
        try:
            req = urllib.request.Request(f"{self.base}/{method}", body, {"Content-Type": kind})
            with urllib.request.urlopen(req, timeout=30):
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                return False
            print(f"Telegram rejected a message ({e.code}). Check the bot token and chat ID.",
                  flush=True)
            return True
        except Exception as e:                                # network trouble: try again
            print(f"Telegram not reachable ({type(e).__name__}), retrying.", flush=True)
            return False


def connect(mode):
    return Telegram(cloud.secret("telegram-bot-token", "TELEGRAM_BOT_TOKEN"),
                    os.environ.get("TELEGRAM_CHAT_ID", ""), mode)


if __name__ == "__main__":
    t = connect("test")
    t.send("Telegram alerts are working.")
    print("Finished." if t.flush(30) else "Not sent within 30 seconds.")
