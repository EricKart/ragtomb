"""Trial state machine and TTC.  ** YOU WRITE THIS (DESIGN.md: "Who writes what"). **

SETUP -> CREATE -> INDEX_WAIT (120 s) -> CONTROL (>=4/5 leak) -> WARM -> T0 -> POLL -> DONE.
t0 = delete/revoke hook success; record request start too (lag lower/upper bound).
TTC = t0 -> start of the final run of >= K CLEAN probes that stays clean to the end; else censored.
Durations on time.monotonic_ns; a probe is timed at its send time; latency stored too.
Cleanup runs even if the trial crashed.
"""
