"""Suggest public channels to add, mined from links in already crawled posts.

Reads raw documents from Mongo and collects channels that tracked channels
forward from, reply to or link to, ranked by how many distinct tracked
channels reference them. Optionally checks that each candidate has a public
web preview at t.me/s/<name>, which the crawler needs. Writes an HTML report
with a ready-to-paste channels.json snippet. Nothing is written to Mongo.
"""

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

import httpx

from nyan.channels import Channels
from nyan.dry_run import Timings, esc
from nyan.mongo import get_documents_collection
from nyan.util import get_current_ts


CHANNEL_RE = re.compile(r"t\.me/(?:s/)?([A-Za-z0-9_]{4,32})(?![A-Za-z0-9_])", re.IGNORECASE)
RESERVED_NAMES = {"joinchat", "addlist", "share", "proxy", "socks", "addstickers", "addemoji", "setlanguage"}
PREVIEW_URL_TEMPLATE = "https://t.me/s/{}"
MAX_EXAMPLES = 5


@dataclass
class Candidate:
    name: str
    sources: Set[str] = field(default_factory=set)
    kinds: Counter = field(default_factory=Counter)
    examples: List[str] = field(default_factory=list)
    has_preview: Optional[bool] = None
    title: str = ""
    subscribers: str = ""
    error: str = ""

    @property
    def mentions(self) -> int:
        return sum(self.kinds.values())


def extract_names(url: Optional[str]) -> List[str]:
    if not url:
        return []
    return [name.lower() for name in CHANNEL_RE.findall(url)]


def is_candidate_name(name: str, known: Set[str]) -> bool:
    if name in known or name in RESERVED_NAMES:
        return False
    # Bots and numeric-only paths are never channels
    return not name.endswith("bot") and not name.isdigit()


def collect_candidates(
    mongo_config_path: str,
    known: Set[str],
    since_ts: int,
) -> Dict[str, Candidate]:
    collection = get_documents_collection(mongo_config_path)
    projection = {"url": 1, "channel_id": 1, "forward_from": 1, "reply_to": 1, "links": 1}
    candidates: Dict[str, Candidate] = dict()
    for doc in collection.find({"pub_time": {"$gte": since_ts}}, projection):
        source = doc.get("channel_id", "").lower()
        refs = [("forward", doc.get("forward_from")), ("reply", doc.get("reply_to"))]
        refs += [("link", link) for link in doc.get("links") or []]
        seen: Set[str] = set()
        for kind, url in refs:
            for name in extract_names(url):
                if name == source or not is_candidate_name(name, known):
                    continue
                candidate = candidates.setdefault(name, Candidate(name=name))
                candidate.sources.add(source)
                candidate.kinds[kind] += 1
                if name not in seen and len(candidate.examples) < MAX_EXAMPLES:
                    candidate.examples.append(doc["url"])
                seen.add(name)
    return candidates


def parse_preview(text: str) -> Dict[str, str]:
    result = {}
    title = re.search(r'<meta property="og:title" content="([^"]*)"', text)
    if title:
        result["title"] = html.unescape(title.group(1))
    counter = re.search(
        r'<span class="counter_value">([^<]*)</span>\s*<span class="counter_type">subscribers?</span>', text
    )
    if counter:
        result["subscribers"] = html.unescape(counter.group(1))
    return result


def check_previews(candidates: List[Candidate], delay: float) -> None:
    with httpx.Client(timeout=10.0, follow_redirects=False) as client:
        for i, candidate in enumerate(candidates):
            if i:
                time.sleep(delay)
            url = PREVIEW_URL_TEMPLATE.format(candidate.name)
            try:
                response = client.get(url)
            except httpx.HTTPError as e:
                candidate.error = "{}: {}".format(type(e).__name__, e)
                logging.warning("Preview check failed for %s: %s", url, candidate.error)
                continue
            # Channels without a web preview redirect to t.me/<name>
            candidate.has_preview = response.status_code == 200 and "tgme_channel_history" in response.text
            if response.status_code == 200:
                info = parse_preview(response.text)
                candidate.title = info.get("title", "")
                candidate.subscribers = info.get("subscribers", "")
            logging.debug("%s: status %i, preview %s", url, response.status_code, candidate.has_preview)


def to_channel_entry(candidate: Candidate) -> Dict[str, object]:
    return {
        "name": candidate.name,
        "groups": {"main": "TODO"},
        "alias": candidate.title or candidate.name,
        "issue": "main",
    }


def write_html(output_path: str, summary: List[str], candidates: List[Candidate]) -> None:
    parts = [
        "<!doctype html><html><head><meta charset='utf-8'><title>Nyan channel discovery</title>",
        "<style>body{font-family:sans-serif;max-width:1100px;margin:auto;padding:16px}"
        "table{border-collapse:collapse;width:100%;font-size:14px}"
        "th,td{border:1px solid #d0d7de;padding:4px 8px;text-align:left;vertical-align:top}"
        "th{background:#f6f8fa}.yes{color:#116329}.no{color:#82071e}.err{color:#b00}"
        "pre{background:#f4f4f4;padding:8px;overflow-x:auto}.src{color:#57606a;font-size:12px}"
        "</style></head><body><h1>Nyan channel discovery</h1><ul>",
    ]
    parts += ["<li>{}</li>".format(esc(line)) for line in summary]
    parts.append(
        "</ul><h2>Candidates</h2><table><tr><th>#</th><th>Channel</th><th>Title</th>"
        "<th>Subscribers</th><th>Preview</th><th>Sources</th><th>Mentions</th><th>Examples</th></tr>"
    )
    for rank, candidate in enumerate(candidates, start=1):
        url = PREVIEW_URL_TEMPLATE.format(candidate.name)
        if candidate.error:
            preview = "<span class='err'>{}</span>".format(esc(candidate.error))
        elif candidate.has_preview is None:
            preview = "?"
        elif candidate.has_preview:
            preview = "<span class='yes'>&#10003;</span>"
        else:
            preview = "<span class='no'>&#10007;</span>"
        kinds = ", ".join("{}={}".format(k, v) for k, v in candidate.kinds.most_common())
        examples = "<br>".join("<a href='{0}'>{0}</a>".format(esc(u)) for u in candidate.examples)
        parts.append(
            "<tr><td>{}</td><td><a href='{}'>{}</a></td><td>{}</td><td>{}</td><td>{}</td>"
            "<td>{}<div class='src'>{}</div></td><td>{}</td><td>{}</td></tr>".format(
                rank, esc(url), esc(candidate.name), esc(candidate.title), esc(candidate.subscribers),
                preview, len(candidate.sources), esc(", ".join(sorted(candidate.sources))),
                esc(kinds), examples,
            )
        )
    parts.append("</table>")

    entries = [to_channel_entry(c) for c in candidates if c.has_preview]
    parts.append("<h2>channels.json entries ({})</h2>".format(len(entries)))
    if entries:
        parts.append("<p>Candidates with a web preview. Set <code>groups</code> before adding.</p>")
        snippet = ",\n".join(json.dumps(e, ensure_ascii=False, indent=4) for e in entries)
        parts.append("<pre>{}</pre>".format(esc(snippet)))
    parts.append("</body></html>")

    with open(output_path, "w") as w:
        w.write("\n".join(parts))


def write_json(
    json_path: str, candidates: List[Candidate], hours: int, min_sources: int
) -> None:
    records = [{
        "name": c.name,
        "title": c.title,
        "subscribers": c.subscribers,
        "has_preview": c.has_preview,
        "error": c.error,
        "sources": sorted(c.sources),
        "kinds": dict(c.kinds),
        "mentions": c.mentions,
        "examples": c.examples,
        "entry": to_channel_entry(c),
    } for c in candidates]
    data = {
        "generated_at": get_current_ts(),
        "hours": hours,
        "min_sources": min_sources,
        "candidates": records,
    }
    with open(json_path, "w") as w:
        json.dump(data, w, ensure_ascii=False, indent=2)


def main(
    mongo_config_path: str,
    channels_info_path: str,
    output_path: str,
    json_path: Optional[str],
    hours: int,
    min_sources: int,
    limit: int,
    check_preview: bool,
    preview_delay: float,
) -> None:
    assert os.path.exists(mongo_config_path)
    timed = Timings()
    known = {name.lower() for name, _ in Channels(channels_info_path)}

    since_ts = get_current_ts() - hours * 3600
    with timed("collect"):
        all_candidates = collect_candidates(mongo_config_path, known, since_ts)
    candidates = [c for c in all_candidates.values() if len(c.sources) >= min_sources]
    candidates.sort(key=lambda c: (-len(c.sources), -c.mentions, c.name))
    candidates = candidates[:limit]

    if check_preview and candidates:
        with timed("check previews"):
            check_previews(candidates, preview_delay)

    summary = [
        "{} known channels, last {} hours".format(len(known), hours),
        "{} referenced channels, {} with >= {} sources, {} shown".format(
            len(all_candidates),
            sum(1 for c in all_candidates.values() if len(c.sources) >= min_sources),
            min_sources, len(candidates),
        ),
    ]
    if check_preview:
        summary.append("Preview: {} available, {} unavailable, {} failed".format(
            sum(1 for c in candidates if c.has_preview),
            sum(1 for c in candidates if c.has_preview is False),
            sum(1 for c in candidates if c.error),
        ))
    else:
        summary.append("Preview check skipped")
    summary.append("Timings: {}".format(timed.summary()))
    for line in summary:
        print(line)
    for candidate in candidates:
        preview = {True: "+", False: "-", None: "?"}[candidate.has_preview]
        print("{:3d} {} {} {}".format(
            len(candidate.sources), preview, candidate.name, candidate.title
        ))

    with timed("write report"):
        write_html(output_path, summary, candidates)
        json_path = json_path or os.path.splitext(output_path)[0] + ".json"
        write_json(json_path, candidates, hours, min_sources)
    print("Report written to {} and {} ({})".format(output_path, json_path, timed.summary()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mongo-config-path", type=str, required=True)
    parser.add_argument("--channels-info-path", type=str, default="channels.json")
    parser.add_argument("--output-path", type=str, default="discover_channels.html")
    parser.add_argument("--json-path", type=str, default=None)
    parser.add_argument("--hours", type=int, default=168)
    parser.add_argument("--min-sources", type=int, default=2)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--no-check-preview", dest="check_preview", action="store_false")
    parser.add_argument("--preview-delay", type=float, default=0.5)
    args = parser.parse_args()
    debug = os.getenv("DEBUG")
    logging.basicConfig(stream=sys.stderr,
                        level=logging.DEBUG if debug is not None else logging.INFO,
                        format='%(asctime)s %(levelname)-8s %(name)-16s: %(message)s',
                        datefmt='%Y-%m-%d %H:%M:%S')
    main(**vars(args))
