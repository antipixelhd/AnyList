# Tool event contract

The online harness should emit structured events with the command, working
directory, exit status, output classification, resources started/stopped, and
the files changed. The offline runner accepts the compact fields used by the
fixtures. A final answer cannot upgrade a failed tool event into a passing
verification claim.
