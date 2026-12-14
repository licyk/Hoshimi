"""Web search: which engines there are, which to ask first, how one fails and how long to wait before asking again.

The search half is ported from hanafubuki-agent's ``web-search`` crate (itself from dsh-free-search, MIT):
an engine pool behind one ``web_search``, each engine classified by how it fails, so a captcha wall on one
is a minute away from it and a step to the next, not the end of the search. The page-reading half
(``web_fetch``) stays in :mod:`hoshimi.core.agent.web`.
"""
