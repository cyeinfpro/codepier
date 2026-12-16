"""Shared allowlist for process-local receipt timings carried by Agent traces."""

RECEIPT_FIELDS = {
    "registered": ("register_queue_ms", "register_run_ms"),
    "accepted": ("receipt_send_ms",),
}


def safe_receipt_detail(stage, detail):
    # New Agent/old Hub combinations simply leave these diagnostics unobserved.
    return {
        key: value
        for key in RECEIPT_FIELDS.get(stage, ())
        if type(value := detail.get(key)) is int and 0 <= value <= 7 * 86400000
    }
