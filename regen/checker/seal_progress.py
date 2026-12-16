"""Bounded liveness signal for the cold seal audit. Never accepts proof evidence."""


class AuditProgress:
    def __init__(self, directory, filenames, idle_seconds):
        self.directory = directory
        self.filenames = filenames
        self.idle_seconds = idle_seconds
        self.hard_limit = 2 * idle_seconds
        self.seen = set()
        self.last_progress = 0.0
        self.next_sample = 0.0

    def _sample(self):
        # The audit directory is cleared before each invocation. Opening a
        # zero-byte TSV precedes Thm.consolidate and is not proof of progress.
        for key, name in self.filenames.items():
            if key in self.seen:
                continue
            try:
                if (self.directory / name).stat().st_size:
                    self.seen.add(key)
            except FileNotFoundError:
                continue

    def deadline(self, elapsed):
        """Return a deadline relative to native process start, bounded even with progress."""
        if elapsed >= self.next_sample or elapsed >= self.last_progress + self.idle_seconds:
            previous = len(self.seen)
            self._sample()
            if len(self.seen) > previous:
                self.last_progress = elapsed
            self.next_sample = elapsed + min(5.0, self.idle_seconds / 10)
        return min(self.hard_limit, self.last_progress + self.idle_seconds)

    def summary(self):
        self._sample()
        return dict(idle_limit_seconds=self.idle_seconds, hard_limit_seconds=self.hard_limit,
                    nonempty_dependency_files=len(self.seen), expected_files=len(self.filenames),
                    first_missing=next((key for key in self.filenames if key not in self.seen), None))
