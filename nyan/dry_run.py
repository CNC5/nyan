"""Replay current configs against the live Mongo state without side effects.

Reads documents, cached annotations and posted clusters from Mongo, re-applies
the current annotator rules, then clusters, ranks and renders exactly like the
daemon does, but writes the would-be messages to an HTML report instead of
sending them. Nothing is written to Mongo and Telegram is never contacted.

For a hard guarantee, point --mongo-config-path at a config with a read-only
Mongo user.
"""

import argparse
import copy
import difflib
import html
import json
import logging
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Tuple, Counter as CounterT

from nyan.annotator import Annotator
from nyan.channels import Channels
from nyan.clusterer import Clusterer
from nyan.clusters import Clusters, Cluster
from nyan.document import (
    Document,
    read_documents_mongo,
    read_annotated_documents_mongo,
)
from nyan.ranker import Ranker
from nyan.renderer import Renderer
from nyan.util import get_current_ts


@dataclass
class FilterReport:
    newly_skipped: List[Tuple[Document, List[str]]] = field(default_factory=list)
    text_changed: List[Tuple[Document, str, List[str]]] = field(default_factory=list)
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


def reannotate_text(annotator: Annotator, doc: Document) -> Document:
    """Re-run the text-only annotator steps, keeping cached embeddings."""
    doc.has_obscene = False
    doc.tokens = None
    pipeline = (
        annotator.process_channels_info,
        annotator.clean_text,
        annotator.tokenize,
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

    cached_docs, remaining_docs = read_annotated_documents_mongo(
        mongo_config_path, docs
    )
    logging.info(
        "%i docs cached, %i docs to annotate", len(cached_docs), len(remaining_docs)
    )
    old_docs = {doc.url: copy.copy(doc) for doc in cached_docs}

    if mode == "full":
        to_annotate = cached_docs + remaining_docs
        annotated_docs = annotator(to_annotate) if to_annotate else []
    else:
        annotated_docs = [reannotate_text(annotator, doc) for doc in cached_docs]
        if remaining_docs:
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
            matched = [ss for ss in text_processor.skip_substrings if ss in raw_text]
            report.newly_skipped.append((doc, matched))
        elif old_text != new_text:
            diff = "\n".join(difflib.unified_diff(
                old_text.splitlines(), new_text.splitlines(),
                "cached", "current", lineterm="", n=1,
            ))
            matched = [ss for ss in text_processor.rm_substrings if ss in raw_text]
            report.text_changed.append((doc, diff, matched))
        if old_doc.has_obscene != doc.has_obscene:
            report.obscene_flipped.append(doc)

    # Docs that full annotation dropped for lacking text
    for doc in cached_docs + remaining_docs:
        if doc.url not in annotated_urls:
            report.discarded["empty text (skipped)"] += 1
    for doc in annotated_docs:
        reason = discard_reason(doc)
        if reason:
            report.discarded[reason] += 1

    return annotator.postprocess(annotated_docs), report


def plan_messages(
    ranked_clusters: Dict[str, List[Cluster]],
    posted_clusters: Clusters,
    renderer: Renderer,
    daemon_config: Dict[str, Any],
) -> List[PlannedMessage]:
    # Mirrors Daemon.send_cluster, mutating only the in-memory posted clusters
    current_ts = get_current_ts()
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


def esc(text: Any) -> str:
    return html.escape(str(text))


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
        "</style></head><body><h1>Nyan dry run</h1><ul>",
    ]
    parts += ["<li>{}</li>".format(esc(line)) for line in summary]
    parts.append("</ul><h2>Messages</h2>")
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
    parts.append("</ul><h3>Newly skipped ({})</h3><ul>".format(
        len(report.newly_skipped)
    ))
    for doc, matched in report.newly_skipped:
        parts.append("<li><a href='{0}'>{0}</a> by {1}</li>".format(
            esc(doc.url), esc(matched)
        ))
    parts.append("</ul><h3>Text changed ({})</h3>".format(len(report.text_changed)))
    for doc, diff, matched in report.text_changed:
        parts.append("<p><a href='{0}'>{0}</a> rm: {1}</p><pre>{2}</pre>".format(
            esc(doc.url), esc(matched), esc(diff)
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
) -> None:
    assert os.path.exists(mongo_config_path)
    with open(daemon_config_path) as r:
        daemon_config: Dict[str, Any] = json.load(r)
    with open(client_config_path) as r:
        client_issues = [i["name"] for i in json.load(r)["issues"]]

    channels = Channels(channels_info_path)
    # No ImageCache: its init creates an index, which is a write
    annotator = Annotator(annotator_config_path, channels, image_cache=None)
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

    current_ts = get_current_ts()
    docs = read_documents_mongo(
        mongo_config_path, current_ts, daemon_config["documents_offset"]
    )
    if not docs:
        logging.warning("No documents in the last %i seconds",
                        daemon_config["documents_offset"])
        return

    final_docs, report = annotate(annotator, docs, mongo_config_path, reannotate)

    posted_clusters = Clusters.load_from_mongo(
        mongo_config_path, current_ts, daemon_config["clusters_offset"]
    )
    posted_clusters.update_documents(final_docs)

    new_clusters = clusterer(final_docs) if final_docs else []
    ranked_clusters = {
        name: clusters for name, clusters in ranker(new_clusters).items()
        if name in client_issues and (issue is None or name == issue)
    }
    planned = plan_messages(ranked_clusters, posted_clusters, renderer, daemon_config)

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
    if reannotate == "text":
        summary.append(
            "Cached docs kept their embeddings and categories, "
            "use --reannotate full to recompute"
        )
    for line in summary:
        print(line)
    for item in planned:
        print("[{}] {}: {}".format(item.issue, item.label, item.cluster.cropped_title))
        if item.error:
            print("    render failed: {}".format(item.error))

    write_html(output_path, summary, planned, report)
    print("Report written to {}".format(output_path))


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
    args = parser.parse_args()
    debug = os.getenv("DEBUG")
    logging.basicConfig(stream=sys.stderr,
                        level=logging.DEBUG if debug is not None else logging.INFO,
                        format='%(asctime)s %(levelname)-8s %(name)-16s: %(message)s',
                        datefmt='%Y-%m-%d %H:%M:%S')
    main(**vars(args))
