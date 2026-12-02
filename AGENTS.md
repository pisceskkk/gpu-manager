# GPU Manager development

This is an independently versioned cooperative scheduler, not a hostile-tenant security boundary.
Keep state, keys, credentials, host identities, logs and build outputs out of Git.
Keep scheduler time injectable and test conflict, preemption and FIFO invariants before deployment.
Never signal a PID based only on a stale observation. Keep base/root and service processes out of test cleanup.
GPU workdir ownership follows the user-authorized cooperative contract; do not silently replace it with enforced launcher identity.
Do not generate deceptive utilization or disguise synthetic work as user jobs.
Run `python -m unittest discover -s tests -v` for meaningful scheduler, API or account changes.
