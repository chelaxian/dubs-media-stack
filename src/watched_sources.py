"""Remove watched episode remnants only from positively identified panel torrents."""
import logging
import os
import re
import stat
import time
from pathlib import Path

import runtime as rt


def _number(name):
    # Reject ranges, multi-episode files and ambiguous repeated markers.
    leaf = name.rsplit('/', 1)[-1]
    hits = list(re.finditer(r'(?i)(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?!\d)', leaf))
    if len(hits) != 1:
        return None
    tail = leaf[hits[0].end():]
    if re.match(r'(?i)(?:[ ._-]*e\d|[-–]\d|[ ._-]+\d{1,3}(?!\d))', tail):
        return None
    return tuple(map(int, hits[0].groups()))


def _safe_name(name):
    if not isinstance(name, str) or not name or len(name) > 4096 or name.startswith('/') or '\\' in name or '\0' in name:
        return False
    return all(x not in ('', '.', '..') for x in name.split('/'))


def _prune_empty(root, managed, torrents):
    """Prune terminal, unreferenced job directories only; never follow links."""
    protected = {t.get('downloadDir', '').rstrip('/').rsplit('/', 1)[-1] for t in torrents}
    jobs = {}
    for entry in managed.values():
        if not isinstance(entry, dict):
            continue
        for member in entry.get('episodes') or []:
            if not isinstance(member, dict):
                continue
            job = member.get('job')
            if isinstance(job, str) and re.fullmatch(r'[0-9a-f]{32}', job):
                jobs.setdefault(job, []).append(member.get('state'))
    removed = 0
    for job, states in jobs.items():
        if job in protected or not all(s in ('done', 'cancelled') for s in states):
            continue
        base = root / job
        if base.is_symlink() or not base.is_dir():
            continue
        # No recursive unlink: rmdir refuses nonempty directories and symlinks.
        for current, dirs, files in os.walk(base, topdown=False, followlinks=False):
            try:
                os.rmdir(current)
                removed += 1
            except OSError:
                pass
    return removed


def clean(m, watched_by_series, dry=False):
    """Inputs come from the same fresh, IMDb-verified MyShows snapshot as cleanup.

    A torrent must be panel-managed and every recorded member must agree on
    its Sonarr and MyShows show identities. Only unambiguous single-episode
    filenames that appear in the freshly watched set are touched.
    """
    managed = m.episodes.read(m.WORKER_STATE / 'managed-downloads.json', {})
    if not isinstance(managed, dict):
        raise ValueError('Invalid managed downloads')
    torrents = m.trpc('torrent-get', {'fields': ['id', 'hashString', 'status', 'downloadDir', 'files', 'fileStats']})['torrents']
    by_hash = {str(t.get('hashString', '')).lower(): t for t in torrents}
    mp = rt.media_paths()
    root = Path(mp['torrent_host'])
    panel = root / 'complete' / 'tv' / 'Panel'
    prefix = mp['downloads'].rstrip('/') + '/complete/tv/Panel/'
    removed = []
    errors = []
    for digest, entry in managed.items():
        if not isinstance(entry, dict):
            continue
        torrent = by_hash.get(str(digest).lower())
        if not torrent or not torrent.get('downloadDir', '').startswith(prefix):
            continue
        members = entry.get('episodes') or []
        if not members or any(not isinstance(x, dict) or not isinstance(x.get('episode'), dict) for x in members):
            continue
        identities = {(x['episode'].get('seriesId'), x['episode'].get('showId')) for x in members}
        if len(identities) != 1:
            continue
        sid, show_id = next(iter(identities))
        snapshot = watched_by_series.get(sid)
        if not snapshot or snapshot['show_id'] != show_id:
            continue
        files = torrent.get('files') or []
        stats = torrent.get('fileStats') or []
        if len(files) != len(stats):
            continue
        targets = []
        for index, file in enumerate(files):
            name = file.get('name')
            if not _safe_name(name) or _number(name) not in snapshot['episodes']:
                continue
            # A member mapped to a different or active episode is never touched.
            if any(x.get('video') == index and (x.get('state') not in ('done', 'cancelled') or (x.get('episode', {}).get('season'), x.get('episode', {}).get('number')) not in snapshot['episodes']) for x in members):
                continue
            raw = torrent['downloadDir'].rstrip('/') + '/' + name
            path = root / raw.removeprefix(mp['downloads'].rstrip('/') + '/')
            try:
                for candidate in (path, path.with_name(path.name + '.part')):
                    candidate = m.safe_path(str(candidate), str(root))
                    if candidate.is_file():
                        fp = m.fingerprint(candidate)
                        targets.append((index, candidate, fp, candidate.stat().st_blocks * 512))
            except (OSError, ValueError):
                continue
        if not targets:
            continue
        if dry:
            removed.extend({'path': str(p), 'bytes': n} for _, p, _, n in targets)
            continue
        indexes = sorted({i for i, _, _, _ in targets})
        active = torrent.get('status', 0) != 0
        try:
            if active:
                m.trpc('torrent-stop', {'ids': [torrent['id']]})
            m.trpc('torrent-set', {'ids': [torrent['id']], 'files-unwanted': indexes})
            for _, path, fingerprint, size in targets:
                m.unlink_media(path, fingerprint)
                removed.append({'path': str(path), 'bytes': size})
            remaining = any(s.get('wanted') for i, s in enumerate(stats) if i not in indexes)
            # Transmission reports missing local data when no files remain
            # selected. There is then no bitmap to verify or transfer to resume.
            if remaining:
                m.trpc('torrent-verify', {'ids': [torrent['id']]})
                if active:
                    m.trpc('torrent-start', {'ids': [torrent['id']]})
        except Exception as exc:
            errors.append({'torrent': torrent.get('id'), 'error': type(exc).__name__})
            logging.warning('Watched torrent cleanup deferred for %s: %s', torrent.get('id'), type(exc).__name__)
    empty = 0 if dry else _prune_empty(panel, managed, torrents)
    return {'files': removed, 'emptyDirs': empty, 'errors': errors, 'time': time.time()}
