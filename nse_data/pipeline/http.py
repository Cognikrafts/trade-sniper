"""Polite, resilient HTTP: throttle + jitter, retries with backoff, cookie re-warm, circuit breaker."""
from __future__ import annotations
import logging
import random
import time as _time

import requests

from .config import HttpConfig

log = logging.getLogger(__name__)


class FetchError(Exception):
    pass


class NotFound(FetchError):
    pass


class CircuitOpen(FetchError):
    pass


class CircuitBreaker:
    def __init__(self, threshold: int, cooldown_s: float, clock=_time.monotonic):
        self.threshold, self.cooldown, self.clock = threshold, cooldown_s, clock
        self.failures, self.opened_at = 0, None

    def allow(self) -> bool:
        return self.opened_at is None or self.clock() - self.opened_at >= self.cooldown  # half-open

    def success(self):
        self.failures, self.opened_at = 0, None

    def failure(self):
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = self.clock()


class RobustSession:
    def __init__(self, name: str, headers: dict, cfg: HttpConfig, warmup_url: str | None = None,
                 session: requests.Session | None = None, sleep=_time.sleep):
        self.name, self.cfg, self.warmup_url, self.sleep = name, cfg, warmup_url, sleep
        self.s = session or requests.Session()
        self.s.headers.update(headers)
        self.breaker = CircuitBreaker(cfg.circuit_fail_threshold, cfg.circuit_cooldown_s)
        self._last = 0.0
        self._warmed = False

    def _throttle(self):
        wait = self.cfg.min_delay_s + random.uniform(0, self.cfg.jitter_s) - (_time.monotonic() - self._last)
        if wait > 0:
            self.sleep(wait)
        self._last = _time.monotonic()

    def _backoff(self, attempt: int):
        self.sleep(random.uniform(0, min(self.cfg.backoff_cap_s, self.cfg.backoff_base_s * 2 ** attempt)))

    def warm(self):
        """Visit the home page to obtain session cookies (required by NSE)."""
        if not self.warmup_url:
            return
        try:
            self._throttle()
            self.s.get(self.warmup_url, timeout=self.cfg.timeout_s)
            self._warmed = True
        except requests.RequestException as e:
            log.warning("%s warm-up failed: %s", self.name, e)

    def get(self, url: str, params: dict | None = None, expect: str = "json", headers: dict | None = None):
        if not self.breaker.allow():
            raise CircuitOpen(f"{self.name}: circuit open (source failing; cooling down)")
        if self.warmup_url and not self._warmed:
            self.warm()
        last_err = None
        for attempt in range(self.cfg.max_retries):
            self._throttle()
            try:
                r = self.s.get(url, params=params, timeout=self.cfg.timeout_s, headers=headers)
            except requests.RequestException as e:
                last_err = e
                self._backoff(attempt)
                continue
            if r.status_code == 404:
                self.breaker.success()
                raise NotFound(url)
            if r.status_code in (401, 403):            # cookies expired / bot protection
                last_err = f"HTTP {r.status_code}"
                self._warmed = False
                self._backoff(attempt)
                self.warm()
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last_err = f"HTTP {r.status_code}"
                self._backoff(attempt)
                continue
            if r.status_code >= 400:
                self.breaker.failure()
                raise FetchError(f"{self.name}: HTTP {r.status_code} for {url}")
            if expect == "json":
                try:
                    data = r.json()
                except ValueError:                     # HTML challenge page instead of JSON
                    last_err = "non-JSON response (likely bot challenge)"
                    self._warmed = False
                    self._backoff(attempt)
                    self.warm()
                    continue
            else:
                data = r.content
                if not data:
                    last_err = "empty body"
                    self._backoff(attempt)
                    continue
            self.breaker.success()
            return data
        self.breaker.failure()
        raise FetchError(f"{self.name}: failed after {self.cfg.max_retries} attempts: {url} ({last_err})")
