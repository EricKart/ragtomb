"""Probe schedule.  ** YOU WRITE THIS (DESIGN.md: "Who writes what"). **

Per class: 250 ms for 0-5 s after t0, 1 s for 5-60 s, 5 s until max_wait; +/-10% jitter.
Concurrency cap (default 4 in flight) and a rate limit, so probing does not change the target.
"""
