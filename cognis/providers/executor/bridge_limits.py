"""Bounds shared by both ends of the controller executor bridge."""

BRIDGE_MAX_CALLS = 128
BRIDGE_MAX_QUEUED_CALLS = 128
BRIDGE_QUEUE_TIMEOUT_SECONDS = 2.0
BRIDGE_MAX_PROGRAM_RPCS = 64
# Deadline for writing one frame. A peer that stops reading must not block a
# writer, or the send lock it holds, for as long as the socket stays open.
BRIDGE_SEND_TIMEOUT_SECONDS = 10.0
