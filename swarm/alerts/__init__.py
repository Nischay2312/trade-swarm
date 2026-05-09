"""Notification layer.

Discord is the default alert target. The public API stays tiny so the
orchestrator does not know whether an alert is a Discord webhook, email,
SMS, or something else later.
"""

from swarm.alerts.discord import (  # noqa: F401
    send_reflection_alert,
    send_signal_alert,
    send_test_alert,
    send_trade_closed,
    send_trade_opened,
)
