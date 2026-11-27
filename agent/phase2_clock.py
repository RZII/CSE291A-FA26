"""Use one Unix-time anchor with the host monotonic clock during Phase 2 trials."""
import os
import time

CLOCK_ENV = "CSE291_PHASE2_CLOCK_ANCHOR"


def anchored_timestamp(monotonic_s: float, unix_s: float):
    return lambda: unix_s + (time.monotonic() - monotonic_s)


clock_anchor = os.environ.get(CLOCK_ENV)
timestamp = anchored_timestamp(*map(float, clock_anchor.split(","))) if clock_anchor else time.time
