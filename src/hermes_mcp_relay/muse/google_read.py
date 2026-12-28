"""Allow only Google document links in answers."""

import html
import re
import unicodedata
from urllib.parse import unquote, urlsplit

URL = re.compile(
    r"""(?i)(?:[a-z][a-z0-9+.-]{0,15}[:：]//|//|www\.)[^\s<>"'\[\]()「」『』、。ぁ-ヿ一-鿿]+"""
)
# Disable Markdown, HTML, automatic domains, protocol-relative URLs, entity
# escapes and custom URI schemes even in malformed or nested markup.
PLAIN = str.maketrans(
    {
        "[": "〔",
        "]": "〕",
        "<": "〈",
        ">": "〉",
        "\\": "∖",
        "/": "∕",
        "&": "＆",
        "@": "＠",
        ":": "∶",
        "：": "∶",
        ".": "·",
        "｡": "。",
        "`": "’",
    }
)


# Permit only punctuation with a safe immediate context. A colon directly
# between an ASCII scheme and Japanese text can still start a custom URI.
SAFE_PUNCTUATION = re.compile(
    r"("
    r"(?<![a-zA-Z0-9_.:])(?:[0-9]+(?:\.[0-9]+|:[0-9]{2}(?::[0-9]{2})?)"
    r"|(?:[0-9]{4}/)?[0-9]{1,2}/[0-9]{1,2})(?![a-zA-Z0-9_]|[.:][0-9])"
    r"|[.:：](?=\s|$)"
    r"|(?<![a-zA-Z0-9+.-])[:：](?=[ぁ-ヿ一-鿿])"
    r"|\.(?=[!?、。「」『』)])"
    r")"
)


def neutralize(text):
    text = re.sub(r"(?<=[a-zA-Z0-9])。(?=[a-zA-Z0-9])", "·", text)
    return "".join(
        piece if i % 2 else piece.translate(PLAIN)
        for i, piece in enumerate(SAFE_PUNCTUATION.split(text))
    )


CHAR_REF = re.compile(r"&#?[A-Za-z0-9]+;")


def google_link(url):
    if CHAR_REF.search(url):
        return False
    try:
        link = urlsplit(url)
        prefixes = {
            "mail.google.com": ("/mail/",),
            "docs.google.com": ("/document/", "/spreadsheets/", "/presentation/"),
            "drive.google.com": ("/file/", "/drive/", "/open"),
            "calendar.google.com": ("/calendar/",),
            "www.google.com": ("/calendar/event",),
        }
        path = unquote(link.path)
        return (
            link.scheme == "https"
            and link.path.startswith(prefixes.get(link.netloc.lower(), ()))
            and "//" not in path
            and "\\" not in path
            and ".." not in path.split("/")
        )
    except ValueError:
        return False


MARKDOWN = re.compile(
    r"(!?)\[([^\[\]\n]*(?:\[[^\[\]\n]*\][^\[\]\n]*)*)\]\(([^()\s<>]+)\)"
)
SAFE_URL = re.compile(r"[A-Za-z0-9._~:/?#@!$&*+,;=%-]+")


def links(text, *, keep_google=True):
    out = []
    previous = 0
    for hit in URL.finditer(text):
        out.append(neutralize(text[previous : hit.start()]))
        link = hit.group().rstrip(".")
        out.append(
            "\n" + link + "\n"
            if keep_google and google_link(link)
            else "（リンク省略）"
        )
        previous = hit.start() + len(link)
    out.append(neutralize(text[previous:]))
    return "".join(out)


def plain(text):
    # Keep the full-width Japanese colon, but normalize disguised markup.
    text = "：".join(
        unicodedata.normalize("NFKC", part) for part in html.unescape(text).split("：")
    )
    text = "".join(
        c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf")
    )
    out = []
    previous = 0
    for hit in MARKDOWN.finditer(text):
        out.append(links(text[previous : hit.start()]))
        image, label, url = hit.groups()
        whole = hit.group(0)
        if image:
            out.append(links(whole, keep_google=False))
        elif google_link(url) and SAFE_URL.fullmatch(url):
            out.append("[" + neutralize(label) + "](" + url + ")")
        else:
            out.append(links(whole))
        previous = hit.end()
    out.append(links(text[previous:]))
    return "".join(out).strip() or "（表示できる本文がありません）"
