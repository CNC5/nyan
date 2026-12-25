import json
import os
from typing import Dict, List, Any

import numpy as np
from scipy.special import expit  # type: ignore
from sklearn.cluster import AgglomerativeClustering  # type: ignore
from sklearn.metrics import pairwise_distances  # type: ignore

from nyan.clusters import Cluster
from nyan.document import Document


class Clusterer:
    def __init__(self, config_path: str):
        assert os.path.exists(config_path)
        with open(config_path) as r:
            self.config: Dict[str, Any] = json.load(r)

    def __call__(self, docs: List[Document]) -> List[Cluster]:
        assert docs, "No docs for clusterer"

        distances_config = self.config["distances"]
        same_channels_penalty = distances_config.get("same_channels_penalty", 1.0)
        fix_same_channels = same_channels_penalty > 1.0
        time_penalty_modifier = distances_config.get("time_penalty_modifier", 1.0)
        fix_time = time_penalty_modifier > 1.0
        time_shift_hours = distances_config.get("time_shift_hours", 4)
        ntp_issues = distances_config.get("no_time_penalty_issues", tuple())
        image_bonus = distances_config.get("image_bonus", 0.0)
        fix_images = image_bonus > 0.0
        if fix_images:
            image_idx2cluster = self.find_image_duplicates(docs)

        min_distance = 0.0
        max_distance = 1.0
        assert docs[0].embedding
        dim = len(docs[0].embedding)
        embeddings = np.zeros((len(docs), dim), dtype=np.float32)
        for i, doc in enumerate(docs):
            embeddings[i, :] = doc.embedding
        distances = pairwise_distances(
            embeddings, metric="cosine", force_all_finite=False
        )
        # Pairwise adjustments as matrix masks; math in float64 like the scalar
        # version, rounded to float32 on each store
        n = len(docs)
        other = ~np.eye(n, dtype=bool)
        if fix_same_channels:
            _, channel_idx = np.unique(
                [doc.channel_id for doc in docs], return_inverse=True
            )
            same_channel = channel_idx[:, None] == channel_idx[None, :]
            mask = other & same_channel
            distances[mask] = np.minimum(
                max_distance, distances[mask].astype(np.float64) * same_channels_penalty
            )
            other &= ~same_channel
        if fix_images:
            counts = np.array([len(doc.embedded_images) for doc in docs])
            min_counts = np.minimum(counts[:, None], counts[None, :])
            max_counts = np.maximum(counts[:, None], counts[None, :])
            labels1 = np.array([image_idx2cluster.get(i, -1) for i in range(n)])
            labels2 = np.array([image_idx2cluster.get(i, -2) for i in range(n)])
            same_image_cluster = labels1[:, None] == labels2[None, :]
            mask = other & (min_counts >= 1) & (max_counts <= 2) & same_image_cluster
            distances[mask] = np.maximum(
                min_distance, distances[mask].astype(np.float64) * (1.0 - image_bonus)
            )
        if fix_time:
            is_ntp = np.array([doc.issue in ntp_issues for doc in docs])
            is_time_fixable_issues = ~(is_ntp[:, None] & is_ntp[None, :])
            pub_times = np.array([doc.pub_time for doc in docs], dtype=np.float64)
            time_diff = np.abs(pub_times[:, None] - pub_times[None, :])
            hours_shifted = (time_diff / 3600) - time_shift_hours
            time_penalty = 1.0 + expit(hours_shifted) * (time_penalty_modifier - 1.0)
            mask = other & is_time_fixable_issues
            distances[mask] = np.minimum(
                max_distance, distances[mask].astype(np.float64) * time_penalty[mask]
            )

        clustering = AgglomerativeClustering(**self.config["clustering"])

        labels = clustering.fit_predict(distances).tolist()

        indices: List[List[int]] = [[] for _ in range(max(labels) + 1)]
        for index, label in enumerate(labels):
            indices[label].append(index)

        clusters = []
        for doc_indices in indices:
            cluster = Cluster()
            for index in doc_indices:
                cluster.add(docs[index])
            doc_indices_np = np.array(doc_indices)
            cluster.save_distances(distances[doc_indices_np, doc_indices_np])
            clusters.append(cluster)
        return clusters

    def find_image_duplicates(self, docs: List[Document]) -> Dict[int, int]:
        if len(docs) < 2:
            return dict()

        embeddings, image2doc = [], []
        for i, doc in enumerate(docs):
            for image in doc.embedded_images:
                embeddings.append(image["embedding"])
                image2doc.append(i)
        if not image2doc:
            return dict()

        if len(embeddings) < 2:
            return dict()

        dim = len(embeddings[0])
        np_embeddings = np.zeros((len(image2doc), dim), dtype=np.float32)
        for i, embedding in enumerate(embeddings):
            np_embeddings[i, :] = embedding

        clustering = AgglomerativeClustering(
            n_clusters=None,
            metric="cosine",
            linkage="average",
            distance_threshold=0.02,
        )

        labels = clustering.fit_predict(np_embeddings).tolist()
        return {image2doc[i]: l for i, l in enumerate(labels)}
