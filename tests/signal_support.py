"""Start a child with the signal dispositions a user's shell gives it.

A user's shell starts a script with SIGINT, SIGTERM and SIGQUIT at their default
dispositions, so a Ctrl-C reaches the script's traps. A CI runner may start the
job with one ignored (SIG_IGN; one hosted Kubernetes runner ignored SIGINT), and
every child inherits it: a non-interactive shell can neither trap nor reset a
signal ignored at its entry, so a test of that Ctrl-C would see it ignored and
fail. subprocess's ``restore_signals`` resets only the signals Python itself
ignores at startup (SIGPIPE, SIGXFSZ), never one the runner ignored.

Pass :func:`terminal_signals` as ``preexec_fn`` to the ``subprocess`` call that
starts the shell under test.
"""

import signal

# The signals a terminal or a user's ``kill`` sends to a foreground script.
TERMINAL_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGQUIT)


def terminal_signals() -> None:
    """In the child, before its exec: each of ``TERMINAL_SIGNALS`` back at SIG_DFL."""
    for sig in TERMINAL_SIGNALS:
        signal.signal(sig, signal.SIG_DFL)
