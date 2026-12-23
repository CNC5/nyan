import logging
import os
import json
from time import sleep
from typing import Dict, Any, Optional, List, Tuple, cast

from sklearn.metrics.pairwise import cosine_similarity  # type: ignore

from nyan.annotator import Annotator
from nyan.client import TelegramClient
from nyan.clusters import Clusters, Cluster
from nyan.clusterer import Clusterer
from nyan.channels import Channels
from nyan.mongo import ImageCache
from nyan.ranker import Ranker
from nyan.renderer import Renderer
from nyan.document import (
    read_documents_file,
    read_documents_mongo,
    Document,
    read_annotated_documents_mongo,
    write_annotated_documents_mongo,
)
from nyan.util import get_current_ts, ts_to_dt


class Daemon:
    def __init__(
        self,
        client_config_path: str,
        annotator_config_path: str,
        clusterer_config_path: str,
        ranker_config_path: str,
        channels_info_path: str,
        renderer_config_path: str,
        daemon_config_path: str,
        mongo_config_path: Optional[str] = None,
    ) -> None:
        self.image_cache: Optional[ImageCache] = None
        if mongo_config_path:
            self.image_cache = ImageCache(mongo_config_path)
        logging.debug("client init")
        self.client = TelegramClient(client_config_path)
        logging.debug("channels init")
        self.channels = Channels(channels_info_path)
        logging.debug("annotator init")
        self.annotator = Annotator(
            annotator_config_path, self.channels, image_cache=self.image_cache
        )
        logging.debug("clusterer init")
        self.clusterer = Clusterer(clusterer_config_path)
        logging.debug("renderer init")
        self.renderer = Renderer(renderer_config_path, self.channels)
        logging.debug("ranker init")
        self.ranker = Ranker(ranker_config_path)
        skipped = [
            c["issue_name"] for c in self.ranker.config["issues"]
            if c["issue_name"] not in self.client.issues
        ]
        if skipped:
            logging.warning(
                "Issues missing from client config will not be posted: %s",
                ", ".join(skipped)
            )

        assert os.path.exists(daemon_config_path)
        with open(daemon_config_path) as r:
            self.config: Dict[str, Any] = json.load(r)

    def run(
        self,
        input_path: Optional[str],
        mongo_config_path: Optional[str],
        posted_clusters_path: Optional[str],
    ) -> None:
        while True:
            self.__call__(input_path, mongo_config_path, posted_clusters_path)

    def __call__(
        self,
        input_path: Optional[str],
        mongo_config_path: Optional[str],
        posted_clusters_path: Optional[str],
    ) -> None:
        assert (
            input_path and not mongo_config_path or mongo_config_path and not input_path
        )
        if input_path and not os.path.exists(input_path):
            logging.info("No input documents!")
            return

        logging.debug("===== New iteration =====")
        clusters_offset = self.config["clusters_offset"]
        posted_clusters = self.load_posted_clusters(
            mongo_config_path, posted_clusters_path, clusters_offset
        )

        documents_offset = self.config["documents_offset"]
        try:
            docs = self.read_documents(input_path, documents_offset, mongo_config_path)
        except Exception as e:
            logging.warning("Failed to read documents: %s", e)
            sleep(10)
            return
        if not docs:
            logging.warning(
                "No documents from any channel in the last %i seconds, "
                "check that the crawler is fetching", documents_offset
            )
            sleep(10)
            return
        annotated_docs = self.annotate_documents(docs, mongo_config_path)

        updates_count = posted_clusters.update_documents(annotated_docs)
        logging.debug("%i updated documents", updates_count)

        new_clusters: List[Cluster] = self.clusterer(annotated_docs)
        logging.debug("%i clusters overall", len(new_clusters))

        ranked_clusters: Dict[str, List[Cluster]] = {
            issue: clusters for issue, clusters in self.ranker(new_clusters).items()
            if issue in self.client.issues
        }
        num_clusters = sum([len(cl) for cl in ranked_clusters.values()])
        logging.debug("%i clusters in all issues after filtering", num_clusters)
        logging.info(
            "Iteration: %i docs, %i clusters, %i after ranking",
            len(docs), len(new_clusters), num_clusters
        )

        for issue, clusters in ranked_clusters.items():
            for cluster in clusters:
                self.send_cluster(
                    cluster,
                    issue,
                    posted_clusters,
                    posted_clusters_path,
                    mongo_config_path,
                )

        if posted_clusters_path:
            posted_clusters.save(posted_clusters_path)
            logging.debug("%i clusters saved to file", len(posted_clusters))
        if mongo_config_path:
            saved_count = posted_clusters.save_to_mongo(mongo_config_path)
            logging.debug("%i clusters saved to Mongo", saved_count)

    def load_posted_clusters(
        self,
        mongo_config_path: Optional[str],
        posted_clusters_path: Optional[str],
        clusters_offset: int,
    ) -> Clusters:
        posted_clusters = Clusters()
        if mongo_config_path:
            logging.debug("Reading clusters from Mongo")
            posted_clusters = Clusters.load_from_mongo(
                mongo_config_path, get_current_ts(), clusters_offset
            )
        elif posted_clusters_path and os.path.exists(posted_clusters_path):
            logging.debug("Reading clusters from file")
            posted_clusters = Clusters.load(posted_clusters_path)
        logging.debug("%i clusters loaded", len(posted_clusters))
        return posted_clusters

    def read_documents(
        self,
        input_path: Optional[str],
        documents_offset: int,
        mongo_config_path: Optional[str],
    ) -> List[Document]:
        if input_path and os.path.exists(input_path):
            logging.debug("Reading docs from file")
            docs = read_documents_file(input_path, get_current_ts(), documents_offset)
        elif mongo_config_path:
            logging.debug("Reading docs from Mongo")
            docs = read_documents_mongo(
                mongo_config_path, get_current_ts(), documents_offset
            )
        else:
            raise AssertionError()
        logging.debug("%i docs loaded", len(docs))
        if docs:
            max_pub_time = ts_to_dt(max([d.pub_time for d in docs])).strftime(
                "%d-%m-%y %H:%M"
            )
            logging.debug("Last document: %s", max_pub_time)
        return docs

    def annotate_documents(
        self, docs: List[Document], mongo_config_path: Optional[str]
    ) -> List[Document]:
        all_annotated_docs: List[Document] = []
        remaining_docs = docs
        if mongo_config_path:
            all_annotated_docs, remaining_docs = read_annotated_documents_mongo(
                mongo_config_path, docs
            )
            logging.debug(
                "%i docs already annotated, %i docs to annotate",
                len(all_annotated_docs), len(remaining_docs)
            )

        if remaining_docs:
            annotated_docs = self.annotator(remaining_docs)
            logging.debug("%i docs annotated", len(annotated_docs))

        if mongo_config_path and remaining_docs:
            write_annotated_documents_mongo(mongo_config_path, annotated_docs)
            all_annotated_docs += annotated_docs

        final_docs = self.annotator.postprocess(all_annotated_docs)
        logging.debug("%i docs before clustering", len(final_docs))

        return final_docs

    def send_cluster(
        self,
        cluster: Cluster,
        issue_name: str,
        posted_clusters: Clusters,
        posted_clusters_path: Optional[str],
        mongo_config_path: Optional[str],
    ) -> None:
        sleep_time = self.config["sleep_time"]
        max_time_updated = self.config["max_time_updated"]

        posted_cluster = posted_clusters.find_similar(
            cluster,
            issue_name,
            min_size_ratio=self.config["similar_min_size_ratio"],
            min_intersection_ratio=self.config["similar_min_intersection_ratio"],
        )
        if posted_cluster:
            message = posted_cluster.get_issue_message(issue_name)
            assert message
            discussion_message = self.client.get_discussion(message)

            new_docs_pub_time = 0
            for doc in cluster.docs:
                if not posted_cluster.has(doc):
                    posted_cluster.add(doc)
                    discussion_text = self.renderer.render_discussion_message(doc)
                    self.client.send_discussion_message(
                        discussion_text, discussion_message
                    )
                    new_docs_pub_time = max(doc.pub_time, new_docs_pub_time)
                    sleep(sleep_time)

            current_ts = get_current_ts()
            time_diff = abs(current_ts - posted_cluster.pub_time_percentile)
            if time_diff < max_time_updated and posted_cluster.changed():
                cluster_text = self.renderer.render_cluster(posted_cluster, issue_name)
                logging.info(
                    "Update message %i at %s: %s",
                    message.message_id, message.issue, posted_cluster.cropped_title
                )

                is_caption = bool(posted_cluster.images) or bool(posted_cluster.videos)
                self.client.update_message(message, cluster_text, is_caption)
            else:
                logging.debug(
                    "Same cluster %i at %s: %s",
                    message.message_id, message.issue, posted_cluster.cropped_title
                )
            return

        cluster_text = self.renderer.render_cluster(cluster, issue_name)
        logging.info("New cluster in %s: %s", issue_name, cluster.cropped_title)

        self.client.update_discussion_mapping(issue_name)

        reply_to = self.calc_reply_to(cluster, posted_clusters, issue_name)
        photo_contents: Dict[str, Tuple[bytes, str]] = dict()
        if self.image_cache:
            photo_contents = self.image_cache.get_many(cluster.images)
        message = self.client.send_message(
            cluster_text,
            issue_name,
            photos=cluster.images,
            photo_contents=photo_contents,
            videos=cluster.videos,
            reply_to=reply_to,
        )
        if message is None:
            return

        cluster.create_time = get_current_ts()
        cluster.messages.append(message)
        posted_clusters.add(cluster)

        logging.info("Message id: %i, saving", message.message_id)
        if posted_clusters_path:
            posted_clusters.save(posted_clusters_path)
        if mongo_config_path:
            posted_clusters.save_to_mongo(mongo_config_path)

        self.client.update_discussion_mapping(issue_name)
        discussion_message = self.client.get_discussion(message)
        if discussion_message.message_id is None:
            logging.warning("No discussion message for %i", message.message_id)
            return
        logging.info("Discussion message id: %i", discussion_message.message_id)

        for doc in cluster.docs:
            discussion_text = self.renderer.render_discussion_message(doc)
            self.client.send_discussion_message(discussion_text, discussion_message)
            sleep(sleep_time)
        return

    def calc_reply_to(
        self, cluster: Cluster, posted_clusters: Clusters, issue_name: str
    ) -> Optional[int]:
        threshold = float(self.config["related_threshold"])

        current_ts = get_current_ts()
        clusters = posted_clusters.get_embedded_clusters(current_ts, issue_name)
        if not clusters:
            return None

        pivot_embedding = [cluster.annotation_doc.embedding]
        embeddings = [cl.embedding for cl in clusters]
        sims = cosine_similarity(pivot_embedding, embeddings)[0]

        max_index = sims.argmax()
        max_sim = sims[max_index]
        best_cluster = clusters[max_index]
        logging.debug(
            "Closest cluster: %.3f %s -> %s",
            max_sim, cluster.cropped_title, best_cluster.cropped_title
        )

        if best_cluster.pub_time_percentile > cluster.pub_time_percentile:
            return None

        if max_sim < threshold:
            return None

        for m in best_cluster.messages:
            if m.issue == issue_name:
                return cast(int, m.message_id)
        return None
