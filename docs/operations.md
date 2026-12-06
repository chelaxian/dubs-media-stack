
Watched-source cleanup uses a fresh authenticated MyShows snapshot and verifies
show identity against Sonarr before removing a panel-managed torrent's
single-episode source or `.part` file. It deselects the file in Transmission
before removal and verifies the torrent afterward; active transfers are
resumed when they still have selected files. Ambiguous multi-episode files,
unidentified torrents, active episode jobs and unsafe paths are retained for
manual inspection. Empty terminal job folders are removed only when no
Transmission torrent references them. Turning off deletion of watched items
also disables this cleanup.
