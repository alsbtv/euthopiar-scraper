# CACHE_REPORT

Unified catalog cache built locally from the full addon index (snapshot 1547 items, 474 browsable catalogs).

- Catalog tasks queued: 474 (from 307 Stremio addons); addons with no browsable catalog (Aniyomi / JS plugin repos): 1380.
- Tasks completed: 4802; failed: 1167 (mostly dead addons: invalid json, HTTP 404/429).
- Unique works: 20337; works with episode data: 1855; unique episodes: 226275; work-source links: 24844.
- Works by type: tv=9159, movie=5382, series=2753, sports=1791, channel=459, sport=383, live=136, jav=109, anime=79, porn=69, audiobook=9, other=8.
- De-duplication: title folded (lowercase, punctuation removed, season/part words dropped) + media type. Same title from several addons merges into one work, episodes keyed by (work, season, episode, source).
- Placeholder titles returned by some addons are filtered out.
- The live server runs the same queue in the background and serves `/bootstrap`, `/cache/status`, `/works`, `/works/{id}/episodes`.
