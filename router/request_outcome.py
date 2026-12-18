"""Decision-record and presentation outcome vocabulary.

These ``outcome_state`` values are the cross-layer contract between the kernel
decision record and the console rendering (``router.api.request_presenter`` and
the logs page).  They live in this neutral module so neither the kernel nor the
presenter has to import the other; the upstream transport no longer records an
execution outcome.
"""

OUTCOME_COMPLETED = "completed"
OUTCOME_UPSTREAM_ERROR = "upstream_error"
OUTCOME_CLIENT_DISCONNECTED = "client_disconnected"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_INCOMPLETE = "incomplete"
OUTCOME_ROUTING_ERROR = "routing_error"
