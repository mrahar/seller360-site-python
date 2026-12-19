"""Catch up on missed webhooks; run every few minutes from cron.

*/5 * * * * cd /srv/myshop && S360_SITE_KEY=... python examples/recover_cron.py
"""

from __future__ import annotations

from site_setup import make_site

if __name__ == "__main__":
    counts = make_site().recover()
    print(f"stock={counts['stock']} prices={counts['prices']} commands={counts['commands']}")
