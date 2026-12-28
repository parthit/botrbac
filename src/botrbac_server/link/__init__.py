"""Link by Stripe: one-time cards for purchases the person approves in Link.

`client.py` talks to Link; `service.py` decides what is asked, and who gets a card.
"""

from .client import HttpLinkApi, LinkApi, LinkOAuth
from .service import LinkService

__all__ = ["HttpLinkApi", "LinkApi", "LinkOAuth", "LinkService"]
