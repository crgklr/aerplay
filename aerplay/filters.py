"""Ad blocking: turn Adblock-style filter lists into WebKit content-blocker rules."""
import json
import re

LISTS = [
    # Ads
    "https://easylist.to/easylist/easylist.txt",
    "https://filters.adtidy.org/extension/ublock/filters/2_without_easylist.txt",
    "https://ublockorigin.github.io/uAssets/filters/filters.txt",
    "https://pgl.yoyo.org/adservers/serverlist.php?hostformat=adblockplus&showintro=0&mimetype=plaintext",
    # Popup and pop-under networks
    "https://raw.githubusercontent.com/hagezi/dns-blocklists/main/adblock/popupads.txt",
    # Malware, phishing, scam pages, in-browser miners
    "https://malware-filter.gitlab.io/malware-filter/urlhaus-filter-agh-online.txt",
    "https://malware-filter.gitlab.io/malware-filter/phishing-filter-agh.txt",
    "https://ublockorigin.github.io/uAssets/filters/badware.txt",
    "https://ublockorigin.github.io/uAssets/filters/resource-abuse.txt",
]
VERSION = 3          # bump to force a rebuild when the converter or the lists change
CHUNK = 30000        # rules per compiled filter
MAX_AGE = 86400      # refresh daily: malware and phishing lists go stale fast

# Ad frames that embed players load from their own or throwaway domains, which no list can name.
EXTRA = [       # WebKit's pattern language has no "or": one line per spelling
    r"[/_.-]ads?[0-9]*\.html",
    r"[/_.-]ads?[0-9]*\.php",
    r"[/_.-]banners?[0-9]*\.html",
    r"[/_.-]banners?[0-9]*\.php",
    r"[/_.-]popups?[0-9]*\.",
    r"[/_.-]popunders?[0-9]*\.",
]

TYPES = {
    "script": "script", "image": "image", "stylesheet": "style-sheet",
    "xmlhttprequest": "fetch", "subdocument": "document", "media": "media",
    "font": "font", "websocket": "websocket", "ping": "ping", "other": "other",
    "popup": "popup", "object": "other",
}
ALL_TYPES = sorted(set(TYPES.values()))
IGNORED_OPTS = {"important", "match-case", "all"}
DOC_OPTS = {"document", "doc"}
PATTERN_OK = re.compile(r"^[A-Za-z0-9_\-.%/:?&=+,;~@!*^|#$()\[\]]+$")
BAD_SELECTOR = re.compile(r":has-text|:-abp-|:xpath|:upward|:remove|:style|:matches-|:contains|:watch-attr|:min-text|:others|:nth-ancestor|[{}]")
DOMAIN_OK = re.compile(r"^[a-z0-9.\-]+$")
SEP = "[^a-zA-Z0-9_.%-]"


def _regex(pattern):
    """Adblock URL pattern -> the regex subset WebKit accepts, or None."""
    if not pattern or not PATTERN_OK.match(pattern) or len(pattern) < 3:
        return None
    if pattern.startswith("/") and pattern.endswith("/") and len(pattern) > 2:
        return None  # raw regex rules use syntax WebKit rejects
    head = tail = ""
    if pattern.startswith("||"):
        head, pattern = r"^[^:]+:(//)?([^/]+\.)?", pattern[2:]
    elif pattern.startswith("|"):
        head, pattern = "^", pattern[1:]
    if pattern.endswith("|"):
        tail, pattern = "$", pattern[:-1]
    if "|" in pattern or not pattern.strip("*^"):
        return None
    pattern = pattern.strip("*")
    out = []
    for ch in pattern:
        if ch == "*":
            out.append(".*")
        elif ch == "^":
            out.append(SEP)
        elif ch in ".?+$()[]{}\\|/":
            out.append("\\" + ch if ch != "/" else "/")
        else:
            out.append(ch)
    return head + "".join(out) + tail


def _domains(value):
    inc, exc = [], []
    for d in value.split("|"):
        d = d.strip().lower()
        neg = d.startswith("~")
        d = d.lstrip("~")
        if not d or not DOMAIN_OK.match(d):
            return None
        (exc if neg else inc).append("*" + d)
    return inc, exc


def _network(line):
    exception = line.startswith("@@")
    if exception:
        line = line[2:]
    pattern, _, opts = line.partition("$")
    if "$" in opts:
        return None
    trigger = {}
    if opts:
        types, negated = set(), set()
        for opt in opts.split(","):
            opt = opt.strip()
            name, _, value = opt.partition("=")
            name = name.lower()
            if name in ("third-party", "3p"):
                trigger["load-type"] = ["third-party"]
            elif name in ("~third-party", "1p", "first-party"):
                trigger["load-type"] = ["first-party"]
            elif name == "domain" and value:
                doms = _domains(value)
                if doms is None:
                    return None
                inc, exc = doms
                if inc:
                    trigger["if-domain"] = inc
                elif exc:
                    trigger["unless-domain"] = exc
            elif name in TYPES:
                types.add(TYPES[name])
            elif name in DOC_OPTS and not exception:
                types.add("document")   # block the page itself: scam and malware sites
            elif name.startswith("~") and name[1:] in TYPES:
                negated.add(TYPES[name[1:]])
            elif name in IGNORED_OPTS:
                continue
            else:
                return None  # csp, redirect, removeparam, document, elemhide ...
        if types:
            trigger["resource-type"] = sorted(types)
        elif negated:
            trigger["resource-type"] = [t for t in ALL_TYPES if t not in negated]
    regex = _regex(pattern)
    if regex is None:
        return None
    trigger["url-filter"] = regex
    action = "ignore-previous-rules" if exception else "block"
    return exception, {"trigger": trigger, "action": {"type": action}}


def _cosmetic(line):
    domains, _, selector = line.partition("##")
    selector = selector.strip()
    if not selector or BAD_SELECTOR.search(selector) or not selector.isascii():
        return None
    trigger = {"url-filter": ".*"}
    if domains:
        inc = []
        for d in domains.split(","):
            d = d.strip().lower()
            if d.startswith("~") or not DOMAIN_OK.match(d):
                return None
            inc.append("*" + d)
        trigger["if-domain"] = inc
    return {"trigger": trigger, "action": {"type": "css-display-none", "selector": selector}}


def convert(texts):
    """Return a list of JSON strings, one per filter to compile."""
    blocks, exceptions, seen = [], [], set()
    for text in texts:
        for line in text.splitlines():
            line = line.strip()
            if not line or line[0] in "![" or line in seen:
                continue
            seen.add(line)
            if "#@#" in line or "#?#" in line or "#$#" in line or "#%#" in line or "#@" in line:
                continue
            if "##" in line:
                rule = _cosmetic(line)
                if rule:
                    blocks.append(rule)
                continue
            res = _network(line)
            if res:
                (exceptions if res[0] else blocks).append(res[1])
    for pattern in EXTRA:
        blocks.append({"trigger": {"url-filter": pattern, "resource-type": ["document", "script"],
                                   "load-context": ["child-frame"]},
                       "action": {"type": "block"}})
    # Exceptions only undo rules compiled into the same filter, so each chunk carries them.
    chunks = [blocks[i:i + CHUNK] for i in range(0, len(blocks), CHUNK)]
    return [json.dumps(chunk + exceptions) for chunk in chunks]
