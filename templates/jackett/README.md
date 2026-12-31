# Extra Jackett definitions

Optional Cardigann definitions for trackers that the stock ones cannot reach.

| File | Source | Notes |
| --- | --- | --- |
| `jacred-kinozal.yml` | Kinozal through the public JacRed mirror `jr.maxvol.pro` | Kinozal search pages require a human verification, so the stock definition fails. Magnet links, no account. |
| `jacred-rutracker.yml` | RuTracker through the same mirror | Same reason. |
| `rudub-web.yml` | `ru2.rudub.work` | RuDub moved to a new site; search and `.torrent` download work without login. |

The mirror is a third party: it sees your search queries and may lag behind the original tracker.

Install: copy the files to `<jackett config>/cardigann/definitions/`, restart Jackett, add the indexers in the Jackett UI, then run `jackett-prowlarr-sync` (or wait for its timer). Disable the broken stock indexers in Prowlarr.

NewStudio note: when its dynamic pages stall halfway, the problem is on the site itself; its releases are also found through RuTracker and Kinozal.
