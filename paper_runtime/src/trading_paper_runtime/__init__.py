from __future__ import annotations

__all__ = [
    "LEGACY_PROTOCOL_VERSION",
    "PROTOCOL_VERSION",
    "RUNTIME_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
]

# paper-runtime.v3 adds the attached-order (OTO/GTC stop) operations
# (docs/volatile-swing-plan.md Step 6B). v2 is still accepted unchanged so the
# main process, which speaks v2, keeps working: a v2 request gets a v2
# response with the v2 operation set, and v3-only operations fail closed
# with UNKNOWN_OPERATION under a v2 envelope.
PROTOCOL_VERSION = "paper-runtime.v3"
LEGACY_PROTOCOL_VERSION = "paper-runtime.v2"
SUPPORTED_PROTOCOL_VERSIONS = (LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION)
RUNTIME_VERSION = "trading-paper-runtime-0.2"
