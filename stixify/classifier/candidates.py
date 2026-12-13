"""Rank incident candidates using public source corroboration before labelling."""

import json
import re
from urllib.parse import urlsplit

import numpy as np


def source_urls(sources):
    for source in sources or ():
        if not isinstance(source, str):
            continue
        source = source.strip()
        if not source.startswith("["):
            yield source
            continue
        # Some legacy uploads stored a serialized URL list as one array entry.
        try:
            entries = json.loads(source)
        except (ValueError, RecursionError):
            continue
        if isinstance(entries, list):
            yield from (entry.strip() for entry in entries if isinstance(entry, str))


def source_hosts(sources):
    hosts = set()
    for source in source_urls(sources):
        try:
            url = urlsplit(source)
            if url.scheme in ("http", "https") and url.hostname and url.username is None:
                hosts.add(url.hostname.rstrip(".").removeprefix("www."))
        except ValueError:
            continue
    return hosts


def candidate_scores(groups, ids, vectors, evidence):
    """Keep coherent groups with at least two distinct, sourced originals."""
    by_id = dict(zip(ids, vectors))
    scores = {}
    for label, members in groups.items():
        hosts = set()
        independent = []
        seen_digests = set()
        for member in members:
            digest, sources = evidence.get(member, (None, None))
            member_hosts = source_hosts(sources)
            if not digest or digest in seen_digests or not member_hosts - hosts:
                continue
            hosts.update(member_hosts)
            seen_digests.add(digest)
            independent.append(member)

        if len(independent) < 2:
            continue
        sample = np.asarray([by_id[member] for member in independent])
        norms = np.linalg.norm(sample, axis=1)
        if not np.all(np.isfinite(norms) & (norms > 0)):
            continue
        centroid = (sample / norms[:, None]).mean(axis=0)
        coherence = float(np.dot(centroid, centroid))
        scores[label] = (len(independent), coherence)

    return scores


_YEAR_SUFFIX = re.compile(r"^(.+?)[\s:–—_-]+(20\d{2})\s*$", re.IGNORECASE)


def exclude_conflicting_editions(groups, titles):
    """Abstain when a group contains different years of the same titled series."""
    accepted = {}
    for label, members in groups.items():
        years_by_series = {}
        for member in members:
            title = (titles.get(member) or "").strip().casefold()
            title = title.removesuffix(".pdf").removesuffix(".md")
            match = _YEAR_SUFFIX.fullmatch(title)
            if not match:
                continue
            stem, year = match.groups()
            words = re.findall(r"[^\W_]+", stem)
            if len(words) >= 3:
                years_by_series.setdefault(tuple(words), set()).add(year)
        if all(len(years) == 1 for years in years_by_series.values()):
            accepted[label] = members
    return accepted


def select_candidates(groups, scores, limit, *, prioritize_support=False):
    if prioritize_support:
        ranked = sorted(scores, key=lambda label: (-scores[label][0], -scores[label][1], label))
    else:
        ranked = sorted(scores, key=lambda label: (-scores[label][1], -scores[label][0], label))
    return {label: groups[label] for label in ranked[:limit]}
