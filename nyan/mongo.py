import json
from datetime import datetime, timezone
from typing import Dict, Any, Sequence, Tuple

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.collection import Collection


def read_config(mongo_config_path: str) -> Dict[str, Any]:
    with open(mongo_config_path) as r:
        mongo_config: Dict[str, Any] = json.load(r)
    return mongo_config


def get_database(mongo_config: Dict[str, Any]) -> Database[Dict[str, Any]]:
    client: MongoClient[Dict[str, Any]] = MongoClient(**mongo_config["client"])
    database_name = mongo_config["database_name"]
    return client[database_name]


def get_documents_collection(mongo_config_path: str) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    documents_collection_name = mongo_config["documents_collection_name"]
    return database[documents_collection_name]


def get_candidate_documents_collection(
    mongo_config_path: str,
) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    name = mongo_config.get("candidate_documents_collection_name", "candidate_documents")
    return database[name]


def get_annotated_documents_collection(
    mongo_config_path: str,
) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    annotated_documents_collection_name = mongo_config[
        "annotated_documents_collection_name"
    ]
    return database[annotated_documents_collection_name]


def get_clusters_collection(mongo_config_path: str) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    clusters_collection_name = mongo_config["clusters_collection_name"]
    return database[clusters_collection_name]


def get_memes_collection(mongo_config_path: str) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    memes_collection_name = mongo_config.get("memes_collection_name", "memes")
    return database[memes_collection_name]


def get_topics_collection(mongo_config_path: str) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    topics_collection_name = mongo_config.get("topics_collection_name", "topics")
    return database[topics_collection_name]


def get_images_collection(mongo_config_path: str) -> Collection[Dict[str, Any]]:
    mongo_config = read_config(mongo_config_path)
    database = get_database(mongo_config)
    images_collection_name = mongo_config.get("images_collection_name", "images")
    return database[images_collection_name]


# Telegram rejects uploaded photos above 10 MB
MAX_IMAGE_SIZE = 10 * 1024 * 1024
DEFAULT_IMAGES_TTL = 86400


class ImageCache:
    """Image bytes fetched during annotation, kept until the CDN links expire."""

    def __init__(self, mongo_config_path: str) -> None:
        mongo_config = read_config(mongo_config_path)
        ttl = mongo_config.get("images_ttl_seconds", DEFAULT_IMAGES_TTL)
        self.collection = get_images_collection(mongo_config_path)
        self.collection.create_index("created_at", expireAfterSeconds=ttl)

    def put(self, url: str, content: bytes, content_type: str) -> None:
        if len(content) > MAX_IMAGE_SIZE:
            return
        self.collection.replace_one(
            {"_id": url},
            {
                "content": content,
                "content_type": content_type,
                "created_at": datetime.now(timezone.utc),
            },
            upsert=True,
        )

    def get_many(self, urls: Sequence[str]) -> Dict[str, Tuple[bytes, str]]:
        if not urls:
            return dict()
        records = self.collection.find({"_id": {"$in": list(urls)}})
        return {r["_id"]: (bytes(r["content"]), r["content_type"]) for r in records}
