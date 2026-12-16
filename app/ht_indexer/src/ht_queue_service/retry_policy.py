class RetryPolicy:
    """How many times a message may be tried again, and how long to wait between tries."""

    BACKOFF_BASE_SECONDS = 1.0
    BACKOFF_MAX_SECONDS = 60.0

    def __init__(self, max_retries: int) -> None:
        self.max_retries = max_retries
        # Failed attempts per message key, kept in memory only: they start again from zero on restart
        self.attempts: dict[str, int] = {}

    def record_failure(self, key: str) -> bool:
        """Record one more failed attempt; True once the message has used up its retries."""
        self.attempts[key] = self.attempts.get(key, 0) + 1
        return self.attempts[key] > self.max_retries

    def clear(self, key: str) -> None:
        """Forget a message that has left the queue."""
        self.attempts.pop(key, None)

    def attempt_label(self, key: str) -> str:
        return f"{self.attempts[key]}/{self.max_retries}"

    def backoff_delay(self, consecutive_failures: int) -> float:
        """Seconds to wait after this many failures in a row (1 or more)."""
        # The exponent is capped so a very long outage cannot overflow the float
        return min(
            self.BACKOFF_BASE_SECONDS * 2.0 ** min(consecutive_failures - 1, 16),
            self.BACKOFF_MAX_SECONDS,
        )
