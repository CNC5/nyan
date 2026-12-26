"""Replay current configs against the live Mongo state without side effects.

Reads documents, cached annotations and posted clusters from Mongo, re-applies
the current annotator rules, then clusters, ranks and renders exactly like the
daemon does, but writes the would-be messages to an HTML report instead of
sending them. Nothing is written to Mongo and Telegram is never contacted.

For a hard guarantee, point --mongo-config-path at a config with a read-only
Mongo user.

With --discovery-path, picked candidates from a discover_channels JSON are
crawled with the crawler's spider and settings into the separate candidate
collections (the only Mongo writes), then added to the replay as if they were
in channels.json. The daemon never reads those collections.
"""

import argparse
import contextlib
import copy
import ctypes
import difflib
import gc
import importlib
import itertools
import json
import logging
import math
import os
import re
import resource
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from typing import (
    Dict, Any, List, Optional, Set, Tuple, Counter as CounterT
)

from nyan.annotator import Annotator
from nyan.channels import Channels
from nyan.clusterer import Clusterer
from nyan.clusters import Clusters, Cluster
from nyan.document import (
    Document,
    read_documents_mongo,
    read_annotated_documents_mongo,
    read_candidate_documents_mongo,
)
from nyan.mongo import read_config
from nyan.ranker import Ranker
from nyan.renderer import Renderer
from nyan.text import TextProcessor
from nyan.util import Timings, esc, get_current_ts


@dataclass
class SkippedDoc:
    doc: Document
    reason: str
    matched: List[str]
    old_text: str
    # Current cleaned text as if no skip rule fired, comparable to old_text
    new_text: str
    # Matches that cleaning removed, shown with context from the checked text
    excerpts: List[str]


@dataclass
class ChangedDoc:
    doc: Document
    matched: List[str]
    old_text: str
    new_text: str


@dataclass
class FilterReport:
    newly_skipped: List[SkippedDoc] = field(default_factory=list)
    text_changed: List[ChangedDoc] = field(default_factory=list)
    obscene_flipped: List[Document] = field(default_factory=list)
    discarded: CounterT[str] = field(default_factory=Counter)
    rm_counts: CounterT[str] = field(default_factory=Counter)
    skip_counts: CounterT[str] = field(default_factory=Counter)


@dataclass
class PlannedMessage:
    issue: str
    label: str
    cluster: Cluster
    text: Optional[str] = None
    error: Optional[str] = None


def discard_reason(doc: Document) -> Optional[str]:
    # Same checks as Document.is_discarded, but named
    if doc.issue is None:
        return "no issue (unknown channel)"
    if doc.groups is None:
        return "no groups"
    if not doc.patched_text:
        return "empty text (skipped)"
    if len(doc.patched_text) < 12:
        return "short text"
    if doc.category == "not_news":
        return "not_news"
    return None


def clean_ignoring_skip(text_processor: TextProcessor, raw_text: str) -> str:
    """TextProcessor.__call__ without the skip checks."""
    text = text_processor.remove_bad_text(raw_text)
    for step in text_processor.pipeline:
        text = step(text)
    return text_processor.remove_bad_text(text).strip()


def excerpt(text: str, ss: str, width: int = 60) -> str:
    start = text.find(ss)
    left = max(0, start - width)
    right = min(len(text), start + len(ss) + width)
    return "{}{}{}".format(
        "…" if left > 0 else "",
        text[left:right].replace("\n", " ⏎ "),
        "…" if right < len(text) else "",
    )


def explain_skip(
    text_processor: TextProcessor, raw_text: str
) -> Tuple[str, List[str], str]:
    """Replay TextProcessor.__call__ stage by stage to find what emptied the text.

    Returns the path name, the matched skip substrings and the text as it was
    right before the deciding check.
    """
    skip_substrings = text_processor.skip_substrings
    matched = [ss for ss in skip_substrings if ss in raw_text]
    if matched:
        return "skip rule on raw text", matched, raw_text
    text = text_processor.remove_bad_text(raw_text)
    for step in text_processor.pipeline:
        text = step(text)
    matched = [ss for ss in skip_substrings if ss in text]
    if matched:
        return "skip rule after cleaning", matched, text
    if not text_processor.remove_bad_text(text).strip():
        return "nothing left after cleaning", [], text
    return "unknown", [], text


def reannotate_text(annotator: Annotator, doc: Document) -> Document:
    """Re-run the text-only annotator steps, keeping cached embeddings."""
    doc.has_obscene = False
    # Tokenize is skipped: it dominates runtime and nothing downstream reads
    # doc.tokens, which the daemon only stores
    doc.tokens = None
    pipeline = (
        annotator.process_channels_info,
        annotator.clean_text,
        annotator.has_obscene,
        annotator.predict_language,
    )
    for step in pipeline:
        doc = step(doc)
    return doc


def annotate(
    annotator: Annotator,
    docs: List[Document],
    mongo_config_path: str,
    mode: str,
    timed: Timings,
) -> Tuple[List[Document], FilterReport]:
    report = FilterReport()
    text_processor = annotator.text_processor
    for doc in docs:
        if not doc.text:
            continue
        for ss in text_processor.rm_substrings:
            report.rm_counts[ss] += int(ss in doc.text)
        for ss in text_processor.skip_substrings:
            report.skip_counts[ss] += int(ss in doc.text)

    with timed("read cache"):
        cached_docs, remaining_docs = read_annotated_documents_mongo(
            mongo_config_path, docs
        )
    logging.info(
        "%i docs cached, %i docs to annotate", len(cached_docs), len(remaining_docs)
    )
    old_docs = {doc.url: copy.copy(doc) for doc in cached_docs}

    if mode == "full":
        to_annotate = cached_docs + remaining_docs
        with timed("annotate"):
            annotated_docs = annotator(to_annotate) if to_annotate else []
    else:
        with timed("reannotate text"):
            annotated_docs = [reannotate_text(annotator, doc) for doc in cached_docs]
        if remaining_docs:
            with timed("annotate"):
                annotated_docs += annotator(remaining_docs)

    annotated_urls = {doc.url for doc in annotated_docs}
    for doc in annotated_docs:
        old_doc = old_docs.get(doc.url)
        if old_doc is None:
            continue
        old_text = old_doc.patched_text or ""
        new_text = doc.patched_text or ""
        raw_text = doc.text or ""
        if old_text and not new_text:
            reason, matched, checked_text = explain_skip(text_processor, raw_text)
            cleaned = clean_ignoring_skip(text_processor, raw_text)
            report.newly_skipped.append(SkippedDoc(
                doc=doc, reason=reason, matched=matched,
                old_text=old_text, new_text=cleaned,
                excerpts=[excerpt(checked_text, ss) for ss in matched
                          if ss not in cleaned],
            ))
        elif old_text != new_text:
            matched = [ss for ss in text_processor.rm_substrings if ss in raw_text]
            report.text_changed.append(ChangedDoc(
                doc=doc, matched=matched, old_text=old_text, new_text=new_text,
            ))
        if old_doc.has_obscene != doc.has_obscene:
            report.obscene_flipped.append(doc)

    # Docs that full annotation dropped for lacking text
    for doc in cached_docs + remaining_docs:
        if doc.url not in annotated_urls:
            report.discarded["empty text (skipped)"] += 1
    for doc in annotated_docs:
        discarded = discard_reason(doc)
        if discarded:
            report.discarded[discarded] += 1

    with timed("postprocess"):
        final_docs = annotator.postprocess(annotated_docs)
    return final_docs, report


def plan_messages(
    ranked_clusters: Dict[str, List[Cluster]],
    posted_clusters: Clusters,
    renderer: Renderer,
    daemon_config: Dict[str, Any],
    current_ts: int,
) -> List[PlannedMessage]:
    # Mirrors Daemon.send_cluster, mutating only the in-memory posted clusters
    planned = []
    for issue, clusters in ranked_clusters.items():
        for cluster in clusters:
            posted_cluster = posted_clusters.find_similar(
                cluster,
                issue,
                min_size_ratio=daemon_config["similar_min_size_ratio"],
                min_intersection_ratio=daemon_config["similar_min_intersection_ratio"],
            )
            target = cluster
            if posted_cluster:
                message = posted_cluster.get_issue_message(issue)
                new_docs = [d for d in cluster.docs if not posted_cluster.has(d)]
                for doc in new_docs:
                    posted_cluster.add(doc)
                time_diff = abs(current_ts - posted_cluster.pub_time_percentile)
                message_id = message.message_id if message else None
                if (
                    time_diff < daemon_config["max_time_updated"]
                    and posted_cluster.changed()
                ):
                    label = "UPDATE of message {}, {} new docs".format(
                        message_id, len(new_docs)
                    )
                else:
                    label = "SAME as message {}, {} new docs, no edit".format(
                        message_id, len(new_docs)
                    )
                target = posted_cluster
            else:
                label = "NEW"

            item = PlannedMessage(issue=issue, label=label, cluster=target)
            try:
                item.text = renderer.render_cluster(target, issue)
            except Exception as e:
                item.error = "{}: {}".format(type(e).__name__, e)
            planned.append(item)
    return planned


def release_memory(annotator: Annotator) -> None:
    """Free the embedder and CLIP before clustering, so peaks do not add up."""
    annotator.release_models()
    gc.collect()
    # Hand freed heap pages back to the OS, glibc only
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def peak_rss_mb() -> float:
    # ru_maxrss is in KiB on Linux
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def load_candidates(discovery_path: str) -> List[Dict[str, Any]]:
    with open(discovery_path) as r:
        candidates: List[Dict[str, Any]] = json.load(r)["candidates"]
    return candidates


def parse_selection(
    line: str, candidates: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    by_name = {c["name"]: c for c in candidates}
    picked: Dict[str, Dict[str, Any]] = dict()
    for token in re.split(r"[\s,]+", line.strip()):
        if not token:
            continue
        if token == "all":
            for c in candidates:
                if c.get("has_preview") is not False:
                    picked[c["name"]] = c
        elif re.fullmatch(r"\d+(-\d+)?", token):
            start, _, end = token.partition("-")
            for i in range(int(start), int(end or start) + 1):
                if not 1 <= i <= len(candidates):
                    raise ValueError("no candidate #{}".format(i))
                picked[candidates[i - 1]["name"]] = candidates[i - 1]
        elif token.lower() in by_name:
            picked[token.lower()] = by_name[token.lower()]
        else:
            raise ValueError("unknown candidate {}".format(token))
    result = []
    for c in picked.values():
        if c.get("has_preview") is False:
            logging.warning("Skip %s: no web preview, the crawler cannot read it", c["name"])
            continue
        result.append(c)
    return result


def pick_candidates(
    candidates: List[Dict[str, Any]], add: Optional[str]
) -> List[Dict[str, Any]]:
    if add is not None:
        return parse_selection(add, candidates)
    if not sys.stdin.isatty():
        logging.warning("No --add and no terminal to ask, adding no candidates")
        return []
    preview_marks = {True: "+", False: "-", None: "?"}
    print("  #  P  src  name / title / subscribers")
    for i, c in enumerate(candidates, start=1):
        print("{:3d}  {}  {:3d}  {}  {}  {}".format(
            i, preview_marks[c.get("has_preview")], len(c["sources"]),
            c["name"], c.get("title", ""), c.get("subscribers", ""),
        ))
    while True:
        line = input("Add (e.g. 1 3 5, 2-4, names, all; Enter for none): ")
        try:
            return parse_selection(line, candidates)
        except ValueError as e:
            print(e)


def crawl_candidates(
    entries: List[Dict[str, Any]], hours: int, mongo_config_path: str
) -> None:
    # Imported here: plain dry runs need neither scrapy nor the crawler code.
    # Via importlib so mypy does not pull the untyped crawler into its strict check
    scrapy_crawler = importlib.import_module("scrapy.crawler")
    scrapy_settings = importlib.import_module("scrapy.settings")
    telegram_spider = importlib.import_module("crawler.spiders.telegram")

    config = read_config(mongo_config_path)
    settings = scrapy_settings.Settings()
    # Same throttling, robots.txt handling and user agent as the live crawler
    settings.setmodule("crawler.settings")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as w:
        json.dump({"channels": entries}, w, ensure_ascii=False)
        channels_file = w.name
    try:
        process = scrapy_crawler.CrawlerProcess(settings, install_root_handler=False)
        process.crawl(
            telegram_spider.TelegramSpider,
            channels_file=channels_file,
            mongo_config_path=mongo_config_path,
            hours=hours,
            documents_collection=config.get(
                "candidate_documents_collection_name", "candidate_documents"
            ),
            state_collection=config.get(
                "candidate_crawler_state_collection_name", "candidate_crawler_state"
            ),
        )
        process.start()
    finally:
        os.remove(channels_file)


def render_line(
    cls: str,
    prefix: str,
    line: str,
    changed: Set[int],
    marks: List[str],
) -> str:
    marked: Set[int] = set()
    for ss in marks:
        pos = line.find(ss) if ss else -1
        while pos != -1:
            marked.update(range(pos, pos + len(ss)))
            pos = line.find(ss, pos + 1)
    chunks = []
    runs = itertools.groupby(
        range(len(line)), key=lambda i: (i in changed, i in marked)
    )
    for (is_changed, is_marked), group in runs:
        indices = list(group)
        chunk = esc(line[indices[0]:indices[-1] + 1])
        if is_marked:
            chunk = "<mark>{}</mark>".format(chunk)
        if is_changed:
            chunk = "<span class='dx'>{}</span>".format(chunk)
        chunks.append(chunk)
    return "<div class='{}'>{}{}</div>".format(cls, prefix, "".join(chunks))


def render_inline(text: str, marks: List[str]) -> str:
    escaped = esc(text)
    for ss in marks:
        escaped = escaped.replace(esc(ss), "<mark>{}</mark>".format(esc(ss)))
    return escaped


def changed_chars(old_line: str, new_line: str) -> Tuple[Set[int], Set[int]]:
    old_changed: Set[int] = set()
    new_changed: Set[int] = set()
    matcher = difflib.SequenceMatcher(None, old_line, new_line, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            old_changed.update(range(i1, i2))
            new_changed.update(range(j1, j2))
    return old_changed, new_changed


def render_diff(
    old_text: str,
    new_text: str,
    marks: Optional[List[str]] = None,
) -> str:
    # Whole-text unified diff: every line shown, so hunk positions are exact
    marks = marks or []
    old_lines, new_lines = old_text.splitlines(), new_text.splitlines()
    rows = [
        "<div class='dm'>--- cached</div>",
        "<div class='dm'>+++ current</div>",
        "<div class='dh'>@@ -1,{} +1,{} @@{}</div>".format(
            len(old_lines), len(new_lines),
            " no text change" if old_lines == new_lines else "",
        ),
    ]
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for line in old_lines[i1:i2]:
                rows.append(render_line("dc", " ", line, set(), marks))
            continue
        old_chunk, new_chunk = old_lines[i1:i2], new_lines[j1:j2]
        removed, added = [], []
        for old_line, new_line in itertools.zip_longest(old_chunk, new_chunk):
            if old_line is not None and new_line is not None:
                old_changed, new_changed = changed_chars(old_line, new_line)
            else:
                old_changed, new_changed = set(), set()
            if old_line is not None:
                removed.append(render_line("dd", "-", old_line, old_changed, marks))
            if new_line is not None:
                added.append(render_line("da", "+", new_line, new_changed, marks))
        rows += removed + added
    return "<div class='diff'>{}</div>".format("".join(rows))


def write_html(
    output_path: str,
    summary: List[str],
    planned: List[PlannedMessage],
    report: FilterReport,
) -> None:
    parts = [
        "<!doctype html><html><head><meta charset='utf-8'><title>Nyan dry run</title>",
        "<style>body{font-family:sans-serif;max-width:900px;margin:auto;padding:16px}"
        ".msg{border:1px solid #ccc;border-radius:8px;padding:12px;margin:12px 0}"
        ".text{white-space:pre-wrap}.label{font-weight:bold}"
        ".err{color:#b00}pre{background:#f4f4f4;padding:8px;overflow-x:auto}"
        ".diff{font-family:monospace;font-size:13px;white-space:pre-wrap;"
        "word-break:break-word;border:1px solid #d0d7de;border-radius:6px;"
        "margin:4px 0 16px;overflow:hidden}"
        ".diff>div{padding:1px 8px;padding-left:2ch;text-indent:-1ch}"
        ".dm{color:#57606a;font-weight:bold;background:#f6f8fa}"
        ".dh{color:#0550ae;background:#ddf4ff}.dc{color:#1f2328}"
        ".da{color:#116329;background:#e6ffec}.dd{color:#82071e;background:#ffebe9}"
        ".da .dx{background:#abf2bc}.dd .dx{background:#ffcecb}"
        "mark{background:#ffd33d;color:inherit}"
        ".excerpt{font-family:monospace;font-size:13px;color:#57606a;margin:0 0 4px}"
        ".reason{font-weight:bold}"
        "</style></head><body><h1>Nyan dry run</h1><ul>",
        *["<li>{}</li>".format(esc(line)) for line in summary],
        "</ul><h2>Messages</h2>",
    ]
    for item in planned:
        parts.append("<div class='msg'><div class='label'>[{}] {}</div>".format(
            esc(item.issue), esc(item.label)
        ))
        if item.error:
            parts.append("<div class='err'>Render failed: {}</div>".format(
                esc(item.error)
            ))
        else:
            parts.append("<div class='text'>{}</div>".format(item.text))
        parts.append("<details><summary>{} docs</summary><ul>".format(
            len(item.cluster.docs)
        ))
        for doc in item.cluster.docs:
            parts.append("<li><a href='{0}'>{0}</a> {1}</li>".format(
                esc(doc.url), esc(doc.cropped_text)
            ))
        parts.append("</ul></details></div>")

    parts.append("<h2>Filter report</h2>")
    parts.append("<h3>Discarded docs</h3><ul>")
    for reason, count in report.discarded.most_common():
        parts.append("<li>{}: {}</li>".format(esc(reason), count))
    parts.append("</ul><h3>Newly skipped ({})</h3>".format(
        len(report.newly_skipped)
    ))
    reasons = Counter(item.reason for item in report.newly_skipped)
    parts.append("<ul>")
    for reason, count in reasons.most_common():
        parts.append("<li>{}: {}</li>".format(esc(reason), count))
    parts.append("</ul>")
    for skipped in report.newly_skipped:
        parts.append(
            "<p><a href='{0}'>{0}</a> <span class='reason'>{1}</span>{2}</p>".format(
                esc(skipped.doc.url), esc(skipped.reason),
                " by {}".format(esc(skipped.matched)) if skipped.matched else "",
            )
        )
        for text in skipped.excerpts:
            parts.append("<p class='excerpt'>removed by cleaning, checked text: "
                         "{}</p>".format(render_inline(text, skipped.matched)))
        parts.append(render_diff(skipped.old_text, skipped.new_text, skipped.matched))
    parts.append("<h3>Text changed ({})</h3>".format(len(report.text_changed)))
    for changed in report.text_changed:
        parts.append("<p><a href='{0}'>{0}</a> rm: {1}</p>{2}".format(
            esc(changed.doc.url), esc(changed.matched),
            render_diff(changed.old_text, changed.new_text),
        ))
    parts.append("<h3>Obscene flag flipped ({})</h3><ul>".format(
        len(report.obscene_flipped)
    ))
    for doc in report.obscene_flipped:
        parts.append("<li><a href='{0}'>{0}</a> now {1}</li>".format(
            esc(doc.url), doc.has_obscene
        ))
    parts.append("</ul><h3>Rule matches in window</h3>")
    for name, counts in (("rm_substrings", report.rm_counts),
                         ("skip_substrings", report.skip_counts)):
        parts.append("<h4>{}</h4><ul>".format(name))
        for ss, count in sorted(counts.items(), key=lambda x: -x[1]):
            parts.append("<li>{}: <code>{}</code></li>".format(count, esc(ss)))
        parts.append("</ul>")
    parts.append("</body></html>")

    with open(output_path, "w") as w:
        w.write("\n".join(parts))


def main(
    mongo_config_path: str,
    client_config_path: str,
    annotator_config_path: str,
    clusterer_config_path: str,
    ranker_config_path: str,
    channels_info_path: str,
    renderer_config_path: str,
    daemon_config_path: str,
    output_path: str,
    reannotate: str,
    issue: Optional[str],
    discovery_path: Optional[str],
    add: Optional[str],
    current_ts: Optional[int],
) -> None:
    assert os.path.exists(mongo_config_path)
    with open(daemon_config_path) as r:
        daemon_config: Dict[str, Any] = json.load(r)
    with open(client_config_path) as r:
        client_issues = [i["name"] for i in json.load(r)["issues"]]

    timed = Timings()
    picked: List[Dict[str, Any]] = []
    if discovery_path:
        picked = pick_candidates(load_candidates(discovery_path), add)
        logging.info("Candidates: %s", ", ".join(c["name"] for c in picked) or "none")
    candidate_names = [c["name"] for c in picked]
    if picked:
        hours = math.ceil(daemon_config["documents_offset"] / 3600)
        with timed("crawl candidates"):
            crawl_candidates([c["entry"] for c in picked], hours, mongo_config_path)

    with timed("load models"):
        channels = Channels(channels_info_path)
        for c in picked:
            channels.add_from_dict(c["entry"], allow_unknown_groups=True)
        # No ImageCache: its init creates an index, which is a write.
        # Models load only if some doc needs full annotation
        annotator = Annotator(
            annotator_config_path, channels, image_cache=None, lazy_models=True
        )
        clusterer = Clusterer(clusterer_config_path)
        ranker = Ranker(ranker_config_path)
        renderer = Renderer(renderer_config_path, channels)

    skipped = [
        c["issue_name"] for c in ranker.config["issues"]
        if c["issue_name"] not in client_issues
    ]
    if skipped:
        logging.warning(
            "Issues missing from client config will not be posted: %s",
            ", ".join(skipped)
        )

    if current_ts is None:
        current_ts = get_current_ts()
    with timed("read docs"):
        docs = read_documents_mongo(
            mongo_config_path, current_ts, daemon_config["documents_offset"]
        )
        candidate_docs = []
        if candidate_names:
            candidate_docs = read_candidate_documents_mongo(
                mongo_config_path, current_ts, daemon_config["documents_offset"],
                candidate_names,
            )
            docs += candidate_docs
    if not docs:
        logging.warning("No documents in the last %i seconds",
                        daemon_config["documents_offset"])
        return

    final_docs, report = annotate(
        annotator, docs, mongo_config_path, reannotate, timed
    )
    logging.info("Peak memory after annotation: %.0f MB", peak_rss_mb())
    release_memory(annotator)

    with timed("read posted clusters"):
        posted_clusters = Clusters.load_from_mongo(
            mongo_config_path, current_ts, daemon_config["clusters_offset"]
        )
        posted_clusters.update_documents(final_docs)

    with timed("cluster"):
        new_clusters = clusterer(final_docs) if final_docs else []
    with timed("rank"):
        ranked_clusters = {
            name: clusters for name, clusters in ranker(new_clusters).items()
            if name in client_issues and (issue is None or name == issue)
        }
    with timed("render"):
        planned = plan_messages(
            ranked_clusters, posted_clusters, renderer, daemon_config, current_ts
        )

    candidate_set = set(candidate_names)
    candidate_only_new = 0
    for item in planned:
        added = sorted({d.channel_id for d in item.cluster.docs} & candidate_set)
        if not added:
            continue
        if item.label == "NEW" and all(
            d.channel_id in candidate_set for d in item.cluster.docs
        ):
            candidate_only_new += 1
        item.label += " +candidates: {}".format(", ".join(added))

    labels = Counter(p.label.split()[0] for p in planned)
    summary = [
        "{} docs read, {} after filtering".format(len(docs), len(final_docs)),
        "{} posted clusters loaded".format(len(posted_clusters)),
        "{} clusters, {} ranked: {}".format(
            len(new_clusters), len(planned),
            ", ".join("{}={}".format(k, len(v)) for k, v in ranked_clusters.items())
        ),
        "Messages: {}".format(
            ", ".join("{}={}".format(k, v) for k, v in labels.items()) or "none"
        ),
        "Filters vs cache: {} newly skipped, {} text changed, {} obscene flipped"
        .format(
            len(report.newly_skipped),
            len(report.text_changed),
            len(report.obscene_flipped),
        ),
        "Discarded: " + ", ".join(
            "{}={}".format(k, v) for k, v in report.discarded.most_common()
        ),
        "Unmatched rules in window: {} rm_substrings, {} skip_substrings".format(
            sum(1 for v in report.rm_counts.values() if v == 0),
            sum(1 for v in report.skip_counts.values() if v == 0),
        ),
    ]
    if candidate_names:
        fetched = Counter(d.channel_id for d in candidate_docs)
        kept = Counter(d.channel_id for d in final_docs)
        posted = Counter(
            d.channel_id for item in planned for d in item.cluster.docs
        )
        summary.append(
            "Candidates: {} messages made only of candidate docs".format(
                candidate_only_new
            )
        )
        for name in candidate_names:
            summary.append(
                "Candidate {}: {} docs fetched, {} after filtering, "
                "{} in messages".format(name, fetched[name], kept[name], posted[name])
            )
    if reannotate == "text":
        summary.append(
            "Cached docs kept their embeddings and categories, "
            "use --reannotate full to recompute"
        )
    summary.append("Timings: {}".format(timed.summary()))
    summary.append("Peak memory: {:.0f} MB".format(peak_rss_mb()))
    for line in summary:
        print(line)
    for item in planned:
        print("[{}] {}: {}".format(item.issue, item.label, item.cluster.cropped_title))
        if item.error:
            print("    render failed: {}".format(item.error))

    with timed("write report"):
        write_html(output_path, summary, planned, report)
    print("Report written to {} ({})".format(output_path, timed.summary()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mongo-config-path", type=str, required=True)
    parser.add_argument("--channels-info-path", type=str, default="channels.json")
    parser.add_argument(
        "--client-config-path", type=str, default="configs/client_config.json"
    )
    parser.add_argument(
        "--annotator-config-path", type=str, default="configs/annotator_config.json"
    )
    parser.add_argument(
        "--clusterer-config-path", type=str, default="configs/clusterer_config.json"
    )
    parser.add_argument(
        "--renderer-config-path", type=str, default="configs/renderer_config.json"
    )
    parser.add_argument(
        "--ranker-config-path", type=str, default="configs/ranker_config.json"
    )
    parser.add_argument(
        "--daemon-config-path", type=str, default="configs/daemon_config.json"
    )
    parser.add_argument("--output-path", type=str, default="dry_run.html")
    parser.add_argument(
        "--reannotate", type=str, choices=("text", "full"), default="text"
    )
    parser.add_argument("--issue", type=str, default=None)
    parser.add_argument("--discovery-path", type=str, default=None)
    parser.add_argument(
        "--add", type=str, default=None,
        help="candidates to add, e.g. '1 3', '2-4', names or 'all'; asks if omitted",
    )
    parser.add_argument(
        "--current-ts", type=int, default=None,
        help="replay as of this unix time, e.g. when a snapshot was taken",
    )
    args = parser.parse_args()
    debug = os.getenv("DEBUG")
    logging.basicConfig(stream=sys.stderr,
                        level=logging.DEBUG if debug is not None else logging.INFO,
                        format='%(asctime)s %(levelname)-8s %(name)-16s: %(message)s',
                        datefmt='%Y-%m-%d %H:%M:%S')
    main(**vars(args))
