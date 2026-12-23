"""Start-up coordination: the scheduler may only start once the gateway sent READY, and only once."""
import threading
import time


class StartupGate:
    def __init__(self):
        self.ready_event = threading.Event()
        self._lock = threading.Lock()
        self.scheduler_started = False
        self.ready_count = 0
        self.first_ready_time = None

    def mark_ready(self):
        """Call on every READY. Returns True only for the first one."""
        with self._lock:
            first = self.ready_count == 0
            self.ready_count += 1
            if first:
                self.first_ready_time = time.time()
        self.ready_event.set()
        return first

    def start_scheduler_once(self, start_fn):
        """Run start_fn() if READY was received and it was not started before. Returns True if it ran."""
        with self._lock:
            if self.scheduler_started or not self.ready_event.is_set():
                return False
            self.scheduler_started = True
        start_fn()
        return True
