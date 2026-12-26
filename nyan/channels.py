import copy
import json
import logging
from typing import Any, Dict, Optional, Iterator, Tuple
from dataclasses import dataclass

from nyan.util import Serializable


@dataclass
class Channel(Serializable):
    name: str
    groups: Dict[str, str]
    alias: str = ""
    master: Optional[str] = None
    disabled: bool = False
    emojis: Optional[Dict[str, str]] = None
    colors: Optional[Dict[str, str]] = None
    issue: Optional[str] = None


class Channels:
    def __init__(self, path: str) -> None:
        self.channels: Dict[str, Channel] = dict()

        with open(path) as r:
            config = json.load(r)
        self.emojis: Dict[str, str] = config["emojis"]
        self.colors: Dict[str, str] = config["colors"]
        self.default_groups: Dict[str, str] = config["default_groups"]
        for channel in config["channels"]:
            self.add_from_dict(channel)

    def add_from_dict(
        self, channel_dict: Dict[str, Any], allow_unknown_groups: bool = False
    ) -> Channel:
        channel = Channel.fromdict(copy.deepcopy(channel_dict))
        assert channel.groups
        assert channel.issue
        for issue, group in self.default_groups.items():
            if issue not in channel.groups:
                channel.groups[issue] = group
        if allow_unknown_groups:
            # Unset groups in speculative entries, e.g. "TODO" from discovery
            for issue, group in list(channel.groups.items()):
                if group not in self.emojis and issue in self.default_groups:
                    logging.warning(
                        "Unknown group %s of %s in issue %s, using %s",
                        group, channel.name, issue, self.default_groups[issue]
                    )
                    channel.groups[issue] = self.default_groups[issue]
        channel.emojis = {
            issue: self.emojis[group] for issue, group in channel.groups.items()
        }
        channel.colors = {
            issue: self.colors[group] for issue, group in channel.groups.items()
        }
        self.add(channel)
        return channel

    def add(self, channel: Channel) -> None:
        self.channels[channel.name] = channel

    def __getitem__(self, chid: str) -> Channel:
        return self.channels[chid]

    def __contains__(self, chid: str) -> bool:
        return chid in self.channels

    def __iter__(self) -> Iterator[Tuple[str, Channel]]:
        return iter(self.channels.items())
