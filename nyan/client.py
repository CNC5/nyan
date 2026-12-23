import logging
import os
import json
from typing import Tuple, Optional, Any, Dict, List, Sequence
from dataclasses import dataclass

from httpx import Timeout, Limits, HTTPTransport, Client, Response

from nyan.util import Serializable


ISSUE_WARNING = "Warning: Missing issue '{issue_name}' in the client config."
# Media send failures that are worth retrying as a plain text message
TEXT_FALLBACK_ERRORS = (
    "Bad Request: message caption is too long",
    "Bad Request: failed to get HTTP URL content",
    "Bad Request: wrong file identifier/HTTP URL specified",
)
NO_CAPTION_ERROR = "Bad Request: there is no caption in the message to edit"
BOT_TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
CHANNEL_ID_ENV = "TELEGRAM_CHANNEL_ID"
DISCUSSION_ID_ENV = "TELEGRAM_DISCUSSION_ID"
ENV_ONLY_KEYS = ("bot_token", "channel_id", "discussion_id")


def issue_env_name(env: str, issue_name: str) -> str:
    return "{}_{}".format(env, issue_name.upper())


def get_bot_token(issue_name: str) -> str:
    issue_env = issue_env_name(BOT_TOKEN_ENV, issue_name)
    token = os.getenv(issue_env) or os.getenv(BOT_TOKEN_ENV)
    if not token:
        raise SystemExit(
            "Bot token for issue '{}' is not set, provide {} or {}".format(
                issue_name, issue_env, BOT_TOKEN_ENV
            )
        )
    return token


def get_chat_id(env: str, issue_name: str, required: bool) -> int:
    issue_env = issue_env_name(env, issue_name)
    value = os.getenv(issue_env)
    if not value:
        if required:
            raise SystemExit(
                "{} for issue '{}' is not set".format(issue_env, issue_name)
            )
        return 0
    try:
        return int(value)
    except ValueError:
        raise SystemExit("{} must be an integer chat id".format(issue_env))


@dataclass
class IssueConfig:
    name: str
    channel_id: int
    discussion_id: int
    bot_token: str
    last_update_id: int = 0


@dataclass
class MessageId(Serializable):
    message_id: int
    issue: str = "main"
    from_discussion: bool = False

    def as_tuple(self) -> Tuple[str, int]:
        return (self.issue, self.message_id)

    def __hash__(self) -> int:
        return hash(self.as_tuple())

    def __eq__(self, another: Any) -> bool:
        if not isinstance(another, MessageId):
            raise NotImplementedError()
        return self.as_tuple() == another.as_tuple()


class TelegramClient:
    def __init__(self, config_path: str) -> None:
        assert os.path.exists(config_path)
        with open(config_path) as r:
            self.config = json.load(r)

        self.host = self.config.get("host", "https://api.telegram.org")
        timeout = Timeout(
            connect=self.config.get("connect_timeout", 30.0),
            read=self.config.get("read_timeout", 30.0),
            write=self.config.get("write_timeout", 30.0),
            pool=self.config.get("pool_timeout", 1.0),
        )
        limits = Limits(
            max_connections=self.config.get("connection_pool_size", 1),
            max_keepalive_connections=self.config.get("connection_pool_size", 1),
        )
        transport = HTTPTransport(retries=self.config.get("retries", 5))
        self.client = Client(timeout=timeout, limits=limits, transport=transport)

        for config in self.config["issues"]:
            stored = [key for key in ENV_ONLY_KEYS if key in config]
            if stored:
                raise SystemExit(
                    "{} must not be stored in {}, use TELEGRAM_* env vars".format(
                        ", ".join(stored), config_path
                    )
                )
        self.issues: Dict[str, IssueConfig] = {
            config["name"]: IssueConfig(
                **config,
                channel_id=get_chat_id(CHANNEL_ID_ENV, config["name"], True),
                discussion_id=get_chat_id(DISCUSSION_ID_ENV, config["name"], False),
                bot_token=get_bot_token(config["name"]),
            )
            for config in self.config["issues"]
        }
        self.discussions: Dict[str, Dict[int, Any]] = {
            issue.name: dict() for _, issue in self.issues.items()
        }
        for issue_name in self.issues:
            self.update_discussion_mapping(issue_name)

    def send_message(
        self,
        text: str,
        issue_name: str,
        photos: Sequence[str] = tuple(),
        animations: Sequence[str] = tuple(),
        videos: Sequence[str] = tuple(),
        reply_to: Optional[int] = None,
        parse_mode: str = "html",
        photo_contents: Optional[Dict[str, Tuple[bytes, str]]] = None,
    ) -> Optional[MessageId]:
        if issue_name not in self.issues:
            logging.warning(ISSUE_WARNING.format(issue_name=issue_name))
            return None
        issue = self.issues[issue_name]
        photo_contents = photo_contents or dict()
        response = None
        if len(photos) == 1:
            response = self._send_photo(
                text,
                photos[0],
                issue=issue,
                reply_to=reply_to,
                parse_mode=parse_mode,
                photo_contents=photo_contents,
            )
        elif len(photos) > 1:
            response = self._send_photos(
                text,
                photos,
                issue=issue,
                reply_to=reply_to,
                parse_mode=parse_mode,
                photo_contents=photo_contents,
            )
        elif len(animations) >= 1:
            response = self._send_animation(
                text,
                animations[0],
                issue=issue,
                reply_to=reply_to,
                parse_mode=parse_mode,
            )
        elif len(videos) >= 1:
            response = self._send_video(
                text, videos[0], issue=issue, reply_to=reply_to, parse_mode=parse_mode
            )
        else:
            response = self._send_text(
                text, issue=issue, reply_to=reply_to, parse_mode=parse_mode
            )

        logging.debug("Send status code: %s", response.status_code)
        if response.status_code == 400 and "description" in response.text:
            response_dict = response.json()
            description = response_dict["description"]
            if description in TEXT_FALLBACK_ERRORS:
                response = self._send_text(
                    text, issue=issue, reply_to=reply_to, parse_mode=parse_mode
                )
                logging.debug("Text only send status code: %s", response.status_code)

        if response.status_code != 200:
            logging.warning("Send error: %s", response.text)
            return None

        result = response.json()["result"]
        message_id = int(
            result["message_id"] if "message_id" in result else result[0]["message_id"]
        )
        return MessageId(message_id=message_id, issue=issue_name, from_discussion=False)

    def send_poll(
        self,
        question: str,
        options: Any,
        issue_name: str,
        reply_to: Optional[int] = None,
    ) -> Response:
        url_template = self.host + "/bot{}/sendPoll"
        issue = self.issues[issue_name]
        params = {
            "chat_id": issue.channel_id,
            "disable_notification": True,
            "question": question,
            "options": json.dumps(options),
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        return self._post(url_template.format(issue.bot_token), params)

    def update_message(self, message: MessageId, text: str, is_caption: bool) -> None:
        assert not message.from_discussion
        issue = self.issues[message.issue]
        message_id = message.message_id
        if not is_caption:
            response = self._edit_text(message_id, text, issue=issue)
        else:
            response = self._edit_caption(message_id, text, issue=issue)
            # Media send may have fallen back to a text message
            if response.status_code == 400 and NO_CAPTION_ERROR in response.text:
                response = self._edit_text(message_id, text, issue=issue)
        logging.debug("Update status code: %s", response.status_code)
        if response.status_code != 200:
            logging.warning("Update error: %s", response.text)

    def update_discussion_mapping(self, issue_name: str) -> None:
        if issue_name not in self.issues:
            logging.warning("Missing issue '%s' in client config", issue_name)
            return None
        issue = self.issues[issue_name]
        updates = self._get_updates(issue)
        if not updates:
            return
        for update in updates:
            if "message" not in update:
                continue
            message = update["message"]
            if "forward_from_chat" not in message:
                continue
            if issue.channel_id != message["forward_from_chat"]["id"]:
                continue
            if issue.discussion_id != message["chat"]["id"]:
                continue
            orig_message_id = message["forward_from_message_id"]
            discussion_message_id = message["message_id"]
            self.discussions[issue.name][orig_message_id] = discussion_message_id

    def get_discussion(self, message: MessageId) -> MessageId:
        discussion_message_id = self.discussions[message.issue].get(
            message.message_id, None
        )
        return MessageId(
            message_id=discussion_message_id, issue=message.issue, from_discussion=True
        )

    def send_discussion_message(
        self,
        text: str,
        discussion_message: MessageId,
        disable_web_page_preview: bool = False,
    ) -> Optional[Response]:
        assert discussion_message.from_discussion
        issue = self.issues[discussion_message.issue]
        if not issue.discussion_id or not discussion_message.message_id:
            return None
        url_template = self.host + "/bot{}/sendMessage"
        params = {
            "chat_id": issue.discussion_id,
            "text": text,
            "parse_mode": "html",
            "disable_web_page_preview": disable_web_page_preview,
            "reply_to_message_id": discussion_message.message_id,
        }
        return self._post(url_template.format(issue.bot_token), params)

    def _send_text(
        self,
        text: str,
        issue: IssueConfig,
        reply_to: Optional[int] = None,
        parse_mode: str = "html",
    ) -> Response:
        url_template = self.host + "/bot{}/sendMessage"
        params = {
            "chat_id": issue.channel_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
            "disable_notification": True,
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        return self._post(url_template.format(issue.bot_token), params)

    def _send_photo(
        self,
        text: str,
        photo: str,
        issue: IssueConfig,
        reply_to: Optional[int] = None,
        parse_mode: str = "html",
        photo_contents: Optional[Dict[str, Tuple[bytes, str]]] = None,
    ) -> Response:
        url_template = self.host + "/bot{}/sendPhoto"
        params: Dict[str, Any] = {
            "chat_id": issue.channel_id,
            "caption": text,
            "parse_mode": parse_mode,
            "disable_notification": True,
        }
        files = None
        if photo_contents and photo in photo_contents:
            content, content_type = photo_contents[photo]
            files = {"photo": ("photo", content, content_type)}
        else:
            params["photo"] = photo
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        return self._post(url_template.format(issue.bot_token), params, files=files)

    def _send_animation(
        self,
        text: str,
        animation: str,
        issue: IssueConfig,
        reply_to: Optional[int] = None,
        parse_mode: str = "html",
    ) -> Response:
        url_template = self.host + "/bot{}/sendAnimation"
        params = {
            "chat_id": issue.channel_id,
            "caption": text,
            "animation": animation,
            "parse_mode": parse_mode,
            "disable_notification": True,
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        return self._post(url_template.format(issue.bot_token), params)

    def _send_video(
        self,
        text: str,
        video: str,
        issue: IssueConfig,
        reply_to: Optional[int] = None,
        parse_mode: str = "html",
    ) -> Response:
        url_template = self.host + "/bot{}/sendVideo"
        params = {
            "chat_id": issue.channel_id,
            "caption": text,
            "video": video,
            "parse_mode": parse_mode,
            "disable_notification": True,
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        return self._post(url_template.format(issue.bot_token), params)

    def _send_photos(
        self,
        text: str,
        photos: Sequence[str],
        issue: IssueConfig,
        reply_to: Optional[int] = None,
        parse_mode: str = "html",
        photo_contents: Optional[Dict[str, Tuple[bytes, str]]] = None,
    ) -> Response:
        url_template = self.host + "/bot{}/sendMediaGroup"
        photo_contents = photo_contents or dict()
        media = []
        files: Dict[str, Tuple[str, bytes, str]] = dict()
        for i, photo in enumerate(photos):
            media_ref = photo
            if photo in photo_contents:
                name = "photo{}".format(i)
                content, content_type = photo_contents[photo]
                files[name] = (name, content, content_type)
                media_ref = "attach://{}".format(name)
            media.append({
                "type": "photo",
                "media": media_ref,
                "caption": text if i == 0 else "",
                "parse_mode": parse_mode,
            })
        params = {
            "chat_id": issue.channel_id,
            "disable_notification": True,
            "media": json.dumps(media),
        }
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        return self._post(url_template.format(issue.bot_token), params, files=files or None)

    def _edit_text(
        self, message_id: int, text: str, issue: IssueConfig, parse_mode: str = "html"
    ) -> Response:
        url_template = self.host + "/bot{}/editMessageText"
        params = {
            "chat_id": issue.channel_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
            "message_id": message_id,
        }
        return self._post(url_template.format(issue.bot_token), params)

    def _edit_caption(
        self, message_id: int, text: str, issue: IssueConfig, parse_mode: str = "html"
    ) -> Response:
        url_template = self.host + "/bot{}/editMessageCaption"
        params = {
            "chat_id": issue.channel_id,
            "message_id": message_id,
            "caption": text,
            "parse_mode": parse_mode,
        }
        return self._post(url_template.format(issue.bot_token), params)

    def _get_updates(self, issue: IssueConfig) -> List[Dict[str, Any]]:
        url_template = self.host + "/bot{}/getUpdates"
        params = {"timeout": 10}
        if issue.last_update_id != 0:
            params["offset"] = issue.last_update_id
        response = self.client.get(
            url_template.format(issue.bot_token), params=params, timeout=20
        )
        if response.status_code != 200:
            return []
        updates: List[Dict[str, Any]] = response.json()["result"]
        for update in updates:
            issue.last_update_id = max(issue.last_update_id, update["update_id"]) + 1
        return updates

    def _post(
        self, url: str, params: Dict[str, Any], files: Optional[Dict[str, Any]] = None
    ) -> Response:
        return self.client.post(url, data=params, files=files)
