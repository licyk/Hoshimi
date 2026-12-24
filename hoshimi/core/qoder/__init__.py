"""The Qoder sites' agent-chat protocol, aligned with magpie's
``@magpie-community/opencode-qoder-auth`` plugin (0.2.112).

Modules, in dependency order:

- :mod:`~hoshimi.core.qoder.region` — the six sites and their hosts;
- :mod:`~hoshimi.core.qoder.encoding` — the ``Encode=1`` body codec;
- :mod:`~hoshimi.core.qoder.cosy` — signing (the desktop app identity);
- :mod:`~hoshimi.core.qoder.auth` — token exchange/refresh and identity;
- :mod:`~hoshimi.core.qoder.catalog` — the model catalogue and specs;
- :mod:`~hoshimi.core.qoder.protocol` — the request envelope;
- :mod:`~hoshimi.core.qoder.stream` — the reply and failure mapping;
- :mod:`~hoshimi.core.qoder.queue` — the scheduler queue (10605);
- :mod:`~hoshimi.core.qoder.usage` — the usage envelope and QwenWork's context;
- :mod:`~hoshimi.core.qoder.checkin` — the daily credits campaigns;
- :mod:`~hoshimi.core.qoder.lingma` — Lingma 1.0 dedicated domains.
"""

from __future__ import annotations

from hoshimi.core.qoder.region import CN, GLOBAL, REGIONS, SITES, QoderSite, region_for, site_for, site_of

__all__ = ["CN", "GLOBAL", "REGIONS", "SITES", "QoderSite", "region_for", "site_for", "site_of"]
