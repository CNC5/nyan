import json
from datetime import datetime, timezone, timedelta

import scrapy
import html2text
from pymongo import MongoClient


def get_current_ts():
    return int(datetime.now(timezone.utc).timestamp())


def process_views(views):
    if "K" in views:
        views = int(float(views.replace("K", "")) * 1000)
    elif "M" in views:
        views = int(float(views.replace("M", "")) * 1000000)
    else:
        views = int(views)
    return views


def parse_post_url(url):
    url = url.split("?")[0]
    channel_id, post_id = url.split("/")[-2:]
    return {
        "url": url,
        "channel_id": channel_id.lower(),
        "post_id": int(post_id)
    }


def to_timestamp(dt_str):
    dt = datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%S+00:00")
    dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def html2text_setup():
    instance = html2text.HTML2Text(bodywidth=0)
    instance.ignore_links = True
    instance.ignore_images = True
    instance.ignore_tables = True
    instance.ignore_emphasis = True
    instance.ul_item_mark = ""
    return instance


class TelegramSpider(scrapy.Spider):
    name = "telegram"
    channel_url_template = "https://t.me/s/{}"
    post_url_template = "https://t.me/{}?embed=1"

    def __init__(self, *args, **kwargs):
        assert "channels_file" in kwargs
        with open(kwargs.pop("channels_file")) as r:
            self.channels = json.load(r)["channels"]
            self.channels = {ch["name"]: ch for ch in self.channels}

        # The dry run passes its own config, e.g. one pointing at a snapshot database
        self.mongo_config_path = kwargs.pop("mongo_config_path", "configs/mongo_config.json")
        with open(self.mongo_config_path) as r:
            config = json.load(r)
        self.mongo_client = MongoClient(**config["client"])
        # Overrides let speculative crawls (dry run candidates) stay out of the live collections
        state_collection_name = kwargs.pop("state_collection", None) or config.get(
            "crawler_state_collection_name", "crawler_state"
        )
        self.documents_collection_name = kwargs.pop("documents_collection", None)
        self.state_collection = self.mongo_client[config["database_name"]][state_collection_name]
        self.fetch_times = {doc["_id"]: doc["last_fetch_time"] for doc in self.state_collection.find()}

        assert "hours" in kwargs
        hours = int(kwargs.pop("hours"))
        self.until_ts = int((datetime.now() - timedelta(hours=hours)).timestamp())
        self.logger.info("Considering last %i hours", hours)

        # Posts newer than last fetch minus this window are re-crawled to refresh views
        self.refresh_seconds = int(float(kwargs.pop("refresh_hours", 3)) * 3600)

        self.html2text = html2text_setup()

        super().__init__(*args, **kwargs)

    async def start(self):
        # Scrapy >= 2.13 entry point; newer versions no longer fall back to start_requests()
        for request in self.start_requests():
            yield request

    def start_requests(self):
        channels = self.channels
        channels = [ch for ch in channels.values() if not ch.get("disabled", False)]
        urls = {self.channel_url_template.format(ch["name"]) for ch in channels}
        current_ts = get_current_ts()
        for url in urls:
            channel_name = url.split("/")[-1]
            last_fetch_time = self.fetch_times.get(channel_name, 0)
            recrawl_time = self.channels[channel_name].get("recrawl_time", 0)
            assert current_ts >= last_fetch_time
            if current_ts - last_fetch_time < recrawl_time:
                self.logger.debug(
                    "Skip %s, current ts: %i, last fetch ts: %i, recrawl interval: %i",
                    url, current_ts, last_fetch_time, recrawl_time
                )
                continue
            stop_ts = max(self.until_ts, last_fetch_time - self.refresh_seconds)
            yield scrapy.Request(url=url, callback=self.parse_channel, cb_kwargs={"stop_ts": stop_ts})

    def closed(self, reason):
        self.mongo_client.close()

    def parse_channel(self, response, stop_ts):
        url = response.url
        channel_name = url.split("/")[-1].split("?")[0]
        history_path = "//body/main/div/section[contains(@class, 'tgme_channel_history')]/div"
        posts = response.xpath(history_path + "/div")

        min_post_id, min_post_ts = None, None
        for post in posts:
            post_path = post.xpath("@data-post")
            post_time = post.css("time.time::attr(datetime)")
            if not post_path or not post_time:
                continue
            post_path, post_time = post_path.get(), post_time.get()

            post_id = int(post_path.split("/")[-1])
            post_ts = to_timestamp(post_time)

            min_post_id = min(post_id, min_post_id) if min_post_id is not None else post_id
            min_post_ts = min(post_ts, min_post_ts) if min_post_ts is not None else post_ts

            post_url = self.post_url_template.format(post_path)
            try:
                item = self._parse_post(post, post_url)
                if item is None:
                    continue
                yield item
            except Exception as e:
                self.logger.warning("Unexpected error at %s: %s", post_url, e)
                continue

        self.state_collection.update_one(
            {"_id": channel_name},
            {"$set": {"last_fetch_time": get_current_ts()}},
            upsert=True
        )
        if not min_post_ts or min_post_ts < stop_ts:
            return
        url = url.split("?")[0]
        url += "?before={}".format(min_post_id)
        yield scrapy.Request(url=url, callback=self.parse_channel, cb_kwargs={"stop_ts": stop_ts})

    def _parse_post(self, post_element, post_url):
        text_path = "div.tgme_widget_message_bubble > div.tgme_widget_message_text"
        text_alt_path = "div.tgme_widget_message_bubble > div.media_supported_cont > div.tgme_widget_message_text"
        views_path = "span.tgme_widget_message_views::text"
        time_path = "time.time::attr(datetime)"
        images_path = "a.tgme_widget_message_photo_wrap::attr(style)"
        videos_path = "video.tgme_widget_message_video::attr(src)"
        reply_path = "a.tgme_widget_message_reply::attr(href)"
        forward_path = "a.tgme_widget_message_forwarded_from_name::attr(href)"

        item = parse_post_url(post_url)
        text_element = post_element.css(text_path)
        text_alt_element = post_element.css(text_alt_path)
        if not text_element and text_alt_element:
            text_element = text_alt_element

        if not text_element:
            # Images only
            return None

        item["text"] = self._parse_html(text_element.extract_first())
        item["links"] = text_element.css("a::attr(href)").getall()
        item["fetch_time"] = get_current_ts()

        views_element = post_element.css(views_path)
        if not views_element:
            # Service messages
            return None

        item["views"] = process_views(views_element.get())

        time_element = post_element.css(time_path)
        item["pub_time"] = to_timestamp(time_element.get())

        item["images"] = []
        image_elements = post_element.css(images_path)
        for image_style in image_elements:
            image_style = image_style.get()
            for style in image_style.split(";"):
                style = style.strip()
                if "background-image" in style:
                    image_url = style.split("url(")[-1][1:-2]
                    item["images"].append(image_url)

        item["videos"] = []
        video_elements = post_element.css(videos_path)
        for video in video_elements:
            item["videos"].append(video.get())

        reply_element = post_element.css(reply_path)
        if reply_element:
            item["reply_to"] = reply_element.get()
        forward_element = post_element.css(forward_path)
        if forward_element:
            item["forward_from"] = forward_element.get()

        return item

    def _parse_html(self, html):
        text = self.html2text.handle(html)
        sentences = [s.strip() for s in text.strip().split("\n") if s.strip()]
        for i, sentence in enumerate(sentences):
            if sentence[-1].isalpha():
                sentences[i] = sentence + "."
        return "\n".join(sentences)
