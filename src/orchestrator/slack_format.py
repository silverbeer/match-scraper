"""Telegram MarkdownV2 → Slack mrkdwn, so one message builder serves both (SB-2079).

Every report builder writes MarkdownV2: specials backslash-escaped, ``*bold*``,
``_italic_``, ``[label](url)`` links. Slack's mrkdwn shares the bold, italic,
strike and code markers, so translation is narrow:

- ``\\X`` becomes a literal ``X``;
- ``[label](url)`` becomes ``<url|label>``;
- ``&``, ``<`` and ``>`` become HTML entities, because Slack reads ``<...>``
  as links and mentions (``<!channel>`` would ping the room). An unescaped
  ``>`` at the start of a line is a MarkdownV2 blockquote, and stays one.
"""

from __future__ import annotations

import re

# Link label and URL may hold escaped characters, e.g. ``[U14\-HG](https://…)``.
_LINK = re.compile(r"\[((?:\\.|[^\]\\])*)\]\(((?:\\.|[^)\\])*)\)")
_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
# Inside <url|label> a "|" or ">" would end the URL early.
_URL_ESCAPES = (("&", "&amp;"), ("<", "%3C"), (">", "%3E"), ("|", "%7C"))


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text, flags=re.DOTALL)


def _plain(text: str) -> str:
    """Translate text outside links, one character at a time."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text):
            literal = text[i + 1]
            out.append(_ENTITIES.get(literal, literal))
            i += 2
            continue
        if char == ">" and (i == 0 or text[i - 1] == "\n"):
            out.append(">")  # a blockquote marker at line start, same in Slack
        else:
            out.append(_ENTITIES.get(char, char))
        i += 1
    return "".join(out)


def _link(match: re.Match[str]) -> str:
    label = _plain(match.group(1))
    url = _unescape(match.group(2))
    for char, entity in _URL_ESCAPES:
        url = url.replace(char, entity)
    return f"<{url}|{label}>"


def mdv2_to_slack(text: str) -> str:
    """Translate one MarkdownV2 message into Slack mrkdwn."""
    out: list[str] = []
    pos = 0
    for match in _LINK.finditer(text):
        out.append(_plain(text[pos : match.start()]))
        out.append(_link(match))
        pos = match.end()
    out.append(_plain(text[pos:]))
    return "".join(out)
