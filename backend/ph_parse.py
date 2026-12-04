"""Pornhub parsing — isolated module.

Only this file talks to pornhub.com. When Pornhub changes its pages, only
this file (and the matching Dart port in app/lib/ph_parse.dart) needs to
change; the HTTP layer (server.py) and the app stay untouched.

Verified live 2026-11-22 from this VM (see ../README.md for evidence):
- Webmasters search: GET https://www.pornhub.com/webmasters/search
  -> 200, {"videos": [30 items]} with title/duration/views/rating/tags/
  categories/thumbs/page URL, but NO playable URL. Used for list/search.
- Detail page: GET https://www.pornhub.com/view_video.php?viewkey=<id>
  with a browser User-Agent -> 200, ~1.6 MB HTML containing
  `var flashvars_<id> = {...}` whose "mediaDefinitions" holds the playable
  URLs: 240/480/720/1080 HLS master.m3u8 on ev-h.phncdn.com, plus one mp4
  entry pointing at /video/get_media which currently returns [] (dead).
  Signed HLS URLs are valid 2h (validto-validfrom = 7200s).
- The same signed HLS URL fetched over IPv4 and IPv6 (two different source
  IPs) both returned 200, and with no Referer/Origin headers at all — so
  the URLs are NOT bound to the requesting IP. A backend may therefore
  issue them and the phone can play them. (Final proof still needs a phone
  playback test; the app falls back to in-app parsing if backend URLs fail.)
- Old tutorials are DEAD: a plain curl without a browser UA used to get a
  702 KB page with no flashvars/mediaDefinitions. A browser UA is required.

Logic here is our own implementation, written from the observed page
structure. yt-dlp's Pornhub extractor was used only as a reference for
the chain shape (age cookie / Origin+Referer on /video/get_media);
no yt-dlp code is vendored, and the `phub` library (AGPLv3) is NOT used.
"""

import http.client
import json
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "https://www.pornhub.com"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

# Age cookies: Pornhub sets these after the age gate. Sending them up front
# keeps age-gated videos reachable without an interactive gate step.
# (Cookie names match yt-dlp's _set_age_cookies, used as reference only.)
DEFAULT_HEADERS = {
    "User-Agent": UA,
    "Cookie": (
        "age_verified=1; accessAgeDisclaimerPH=1; "
        "accessAgeDisclaimerUK=1; accessPH=1"
    ),
}

TIMEOUT = 30


class ParseError(Exception):
    """Pornhub answered, but not in the shape we expect (page changed?)."""


def _get(url, extra_headers=None):
    headers = dict(DEFAULT_HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers, method="GET")
    last = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError:
            raise  # real HTTP status: retrying will not help
        except http.client.HTTPException as exc:
            # IncompleteRead / RemoteDisconnected. A partial body is
            # still usable for HTML parsing.
            if isinstance(exc, http.client.IncompleteRead) and exc.partial:
                return 200, exc.partial
            last = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last = exc
        if attempt == 0:
            time.sleep(0.5)
    raise ParseError(f"fetch failed for {url}: {last}")


def _get_json(url, extra_headers=None):
    last = None
    for attempt in range(2):
        status, body = _get(url, extra_headers)
        if status != 200:
            raise ParseError(f"HTTP {status} from {url}")
        try:
            return json.loads(body.decode("utf-8"))
        except Exception as exc:
            # Truncated body from a dropped connection: retry once.
            last = ParseError(f"bad JSON from {url}: {exc}")
            if attempt == 0:
                time.sleep(0.5)
    raise last


def _clean_video(v):
    """Normalize one Webmasters video dict to the app's VideoItem shape."""
    return {
        "viewkey": v.get("video_id", ""),
        "title": v.get("title", ""),
        "duration": v.get("duration", ""),
        "views": v.get("views", 0),
        "rating": v.get("rating", 0),
        "thumb": v.get("thumb", "") or v.get("default_thumb", ""),
        "url": v.get("url", ""),
        "publish_date": v.get("publish_date", ""),
        "tags": [t.get("tag_name", "") for t in v.get("tags", [])],
        "categories": [c.get("category", "") for c in v.get("categories", [])],
        "pornstars": [p.get("pornstar_name", "") for p in v.get("pornstars", [])],
    }


def search(query="", page=1, ordering="mostviewed", period="weekly"):
    """Webmasters search. Empty query + ordering=mostviewed is the Home feed.

    ordering: mostviewed | toprated | longest | mostrecent
    period: weekly | monthly | alltime (only used with mostviewed/toprated)
    Returns {"videos": [VideoItem...], "page": n}.
    """
    params = {"page": page}
    if query:
        params["search"] = query
    if ordering:
        params["ordering"] = ordering
    # Period is only honoured with mostviewed + a real query: empty search +
    # period=weekly now answers {"code":"2001","message":"No Videos found!"},
    # and toprated/mostrecent + period=weekly return an HTML page instead of
    # JSON (both verified live 2026-11-25). Every ordering works without it.
    if period and ordering == "mostviewed" and query:
        params["period"] = period
    url = BASE + "/webmasters/search?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    if "videos" not in data:
        # API error shape, e.g. {"code":"2001","message":"No Videos found!"}:
        # raise so callers fall back instead of serving an empty list.
        raise ParseError(f"unexpected Webmasters search shape: {str(data)[:200]}")
    videos = data.get("videos", [])
    return {"videos": [_clean_video(v) for v in videos], "page": page}


MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36"
)


def _balanced_ul(html, open_pattern):
    """Balanced <ul> extraction starting at the first <ul> matching
    open_pattern; returns None when not found or unclosed."""
    m = re.search(open_pattern, html)
    if not m:
        return None
    depth = 0
    for t in re.finditer(r"</?ul\b[^>]*>", html[m.start():]):
        if t.group(0).startswith("</"):
            depth -= 1
        else:
            depth += 1
        if depth == 0:
            return html[m.start():m.start() + t.end()]
    return None


def parse_site_home(html):
    """Main video list out of the mobile home page (?o=mv&t=w).

    Same anchor the app uses (app/lib/ph_parse.dart parseSiteHome):
    the <ul class="...browseVideo-tabSplit..."> section, cards keyed by
    data-video-vkey ([0-9a-z]+, NOT hex-only). No rating on site cards.
    """
    section = _balanced_ul(
        html, r'<ul[^>]*class="[^"]*browseVideo-tabSplit[^"]*"[^>]*>'
    )
    if section is None:
        raise ParseError("home video list not found")
    videos = []
    for m in re.finditer(
        r'<li\b[^>]*data-video-vkey="([0-9a-z]+)"[^>]*>.*?</li>', section, re.S
    ):
        block = m.group(0)
        vkey = m.group(1)
        title_m = re.search(r'alt="([^"]+)"', block)
        title = _unescape_html(title_m.group(1)).strip() if title_m else ""
        if not title:
            title_m = re.search(
                r'<div class="title">\s*<a[^>]*>(.*?)</a>', block, re.S
            )
            title = (
                _unescape_html(re.sub(r"<[^>]*>", "", title_m.group(1)).strip())
                if title_m
                else ""
            )
        if not title:
            continue
        thumb_m = re.search(
            r'data-poster="(https://[^"]*phncdn[^"]*)"', block
        ) or re.search(r'src="(https://[^"]*phncdn[^"]*)"', block)
        thumb = _unescape_html(thumb_m.group(1)) if thumb_m else ""
        dur_m = re.search(r'<span class="time">([^<]+)</span>', block)
        duration = dur_m.group(1).strip() if dur_m else ""
        views_m = re.search(r'<div class="views">\s*([\d.,]+)\s*([KM])?', block)
        views = (
            _parse_views(
                (views_m.group(1) or "") + (views_m.group(2) or "")
            )
            if views_m
            else 0
        )
        videos.append(
            {
                "viewkey": vkey,
                "title": title,
                "duration": duration,
                "views": views,
                "rating": 0,
                "thumb": thumb,
                "url": BASE + "/view_video.php?viewkey=" + vkey,
                "publish_date": "",
                "tags": [],
                "categories": [],
                "pornstars": [],
            }
        )
    if not videos:
        raise ParseError("no videos parsed from site home")
    return videos


def site_home(page=1):
    """Home feed from the mobile site home page (fallback when the API
    fails). One retry, like the app: the site intermittently 302s/empties
    the first request."""
    url = BASE + f"/video?o=mv&t=w&page={page}"
    last = None
    for attempt in range(2):
        try:
            status, body = _get(
                url,
                extra_headers={"User-Agent": MOBILE_UA, "Referer": BASE + "/"},
            )
            if status != 200:
                raise ParseError(f"site home HTTP {status}")
            return {
                "videos": parse_site_home(body.decode("utf-8", errors="ignore")),
                "page": page,
            }
        except ParseError as exc:
            last = exc
            if attempt == 0:
                time.sleep(0.5)
    raise last or ParseError("site home failed")


_ASIAN_CATEGORIES = {
    "asian", "japanese", "chinese", "korean", "thai", "filipino",
    "vietnamese", "indian", "indonesian", "malaysian", "taiwanese",
    "cambodian", "laotian", "bangladeshi", "pakistani", "nepali",
    "mongolian", "singaporean", "sri lankan", "burmese",
}
# Words that mark a video Asian in a title or tag phrase. Word-boundary
# so "india" never matches "indiana" and "china" never matches
# "chinese" (both spellings are listed separately).
_ASIAN_WORDS = re.compile(
    r"\b(asian|japanese|japan|jav|chinese|china|korean|korea|thai|thailand"
    r"|filipina|filipino|philippines|vietnamese|vietnam|indian|india"
    r"|indonesian|indonesia|taiwanese|taiwan|hong\s*kong|tokyo|beijing"
    r"|shanghai|malaysian|malaysia|singaporean|singapore|cambodian"
    r"|cambodia|laotian|laos|bangladeshi|bangladesh|pakistani|pakistan"
    r"|nepali|nepal|mongolian|mongolia|sri\s*lankan|sri\s*lanka|burmese"
    r"|myanmar|khmer)\b",
    re.IGNORECASE,
)


def is_asian(video):
    """True if a video looks Asian. API videos carry categories/tags;
    site cards carry neither, so those are judged by title alone.
    Applied to the HOME feed only (see home()) — search, categories
    and author pages are untouched."""
    for c in video.get("categories") or []:
        if str(c).strip().lower() in _ASIAN_CATEGORIES:
            return True
    # Tags are free-form phrases ("japanese hottie", "asian teen"),
    # so substring, not exact match — exact match leaked Japanese
    # videos whose tags are phrases.
    for t in video.get("tags") or []:
        if _ASIAN_WORDS.search(str(t)):
            return True
    title = video.get("title") or ""
    for ch in title:
        if "\u3040" <= ch <= "\u30ff":  # hiragana / katakana
            return True
        if "\u4e00" <= ch <= "\u9fff":  # CJK ideographs (kanji / hanzi)
            return True
        if "\uac00" <= ch <= "\ud7a3":  # hangul
            return True
    if _ASIAN_WORDS.search(title):
        return True
    return False


def home(page=1):
    """Home feed: most-viewed THIS WEEK from the mobile site home page
    (?o=mv&t=w) — the Webmasters API cannot do weekly most-viewed with
    an empty search (period=weekly returns code 2001). Falls back to the
    API all-time most-viewed when the site parse fails. Asian videos
    are filtered out of both sources (see is_asian); the list is
    never topped up from page 2, so it may come back shorter than 30 —
    and never contains an Asian video to fill it."""
    try:
        result = site_home(page)
        result["videos"] = [v for v in result["videos"] if not is_asian(v)]
        if result["videos"]:
            return result
    except ParseError:
        pass
    result = search("", page, "mostviewed", "")
    result["videos"] = [v for v in result["videos"] if not is_asian(v)]
    return result


def categories():
    """Webmasters category list. Returns {"categories": [{id, category}]}."""
    return _get_json(BASE + "/webmasters/categories")


def video_by_id(viewkey):
    """Webmasters detail for one video (metadata only, no playable URL)."""
    url = BASE + "/webmasters/video_by_id?" + urllib.parse.urlencode(
        {"id": viewkey}
    )
    data = _get_json(url)
    video = data.get("video")
    if not video:
        raise ParseError(f"no video in video_by_id for {viewkey}")
    return _clean_video(video)


def _extract_flashvars(html):
    """Find `var flashvars_<n> = {...};` and parse the {...} with a
    balanced-brace scan (regex alone breaks: the JSON contains nested
    objects and '}' inside strings is rare but braces nest deeply)."""
    marker = html.find("var flashvars_")
    if marker < 0:
        raise ParseError("flashvars block not found in detail page")
    start = html.find("{", marker)
    if start < 0:
        raise ParseError("flashvars object not found")
    depth = 0
    in_str = False
    esc = False
    i = start
    while i < len(html):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
        i += 1
    if depth != 0:
        raise ParseError("unterminated flashvars object")
    try:
        return json.loads(html[start : i + 1])
    except Exception as exc:
        raise ParseError(f"flashvars JSON unparsable: {exc}") from exc


def _unescape_html(s):
    return (
        s.replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#039;", "'")
        .replace("&apos;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&#39;", "'")
    )


def _parse_views(raw):
    """'2.2M' -> 2200000, '179K' -> 179000, '1,234' -> 1234."""
    s = raw.strip().replace(",", "")
    if not s:
        return 0
    m = re.match(r"^([\d.]+)\s*([KM])?$", s)
    if not m:
        try:
            return int(s)
        except ValueError:
            return 0
    value = float(m.group(1))
    if m.group(2) == "M":
        return round(value * 1000000)
    if m.group(2) == "K":
        return round(value * 1000)
    return round(value)


def parse_site_list(html):
    """Parse the #videoCategory list out of a /video listing page.

    Verified live 2026-11-22: /video?c=37 returns 30 items, page=2 works.
    Only the <ul id="videoCategory"> section is parsed — the header
    dropdown menus contain the same item markup and must be excluded.
    No rating is shown in the list, so rating is 0 for these items."""
    start = html.find('<ul id="videoCategory"')
    if start < 0:
        raise ParseError("videoCategory list not found")
    section = _balanced_ul(html, r'<ul id="videoCategory"')
    if section is None:
        raise ParseError("videoCategory list not closed")
    videos = []
    for block in re.findall(r'<li class="pcVideoListItem.*?</li>', section, re.S):
        m = re.search(r'data-video-vkey="([0-9a-z]+)"', block)
        if not m:
            continue
        vkey = m.group(1)
        title_m = re.search(
            r'<span class="title">\s*<a[^>]*>(.*?)</a>', block, re.S
        )
        title = (
            _unescape_html(re.sub(r"<[^>]*>", "", title_m.group(1)).strip())
            if title_m
            else ""
        )
        if not title:
            continue
        thumb_m = re.search(r'(?:src|data-mediumthumb)="(https://[^"]*phncdn[^"]*)"', block)
        thumb = thumb_m.group(1) if thumb_m else ""
        dur_m = re.search(r'<var class="duration">([^<]+)</var>', block)
        duration = dur_m.group(1).strip() if dur_m else ""
        views_m = re.search(r'<span class="views"><var>([^<]+)</var>', block)
        views = _parse_views(views_m.group(1)) if views_m else 0
        videos.append(
            {
                "viewkey": vkey,
                "title": title,
                "duration": duration,
                "views": views,
                "rating": 0,
                "thumb": thumb,
                "url": BASE + "/view_video.php?viewkey=" + vkey,
                "publish_date": "",
                "tags": [],
                "categories": [],
                "pornstars": [],
            }
        )
    if not videos:
        raise ParseError("no videos parsed from site list")
    return videos


def category_videos(category_id, page=1):
    """Videos inside one category (site page /video?c=<id>). One retry:
    the page is ~1.2 MB and the connection sometimes drops mid-body."""
    url = BASE + "/video?c=" + urllib.parse.quote(str(category_id)) + f"&page={page}"
    last = None
    for attempt in range(2):
        try:
            status, body = _get(url)
            if status != 200:
                raise ParseError(f"category page HTTP {status} for {category_id}")
            return {
                "videos": parse_site_list(body.decode("utf-8", errors="ignore")),
                "page": page,
            }
        except ParseError as exc:
            last = exc
            if attempt == 0:
                time.sleep(0.5)
    raise last or ParseError("category page failed")


def _parse_author_cards(section):
    """One author-list section's cards, in page order. Mirror of
    app/lib/ph_parse.dart _parseAuthorCards: both duration/views markup
    variants accepted (channel/user: span.time + div.views;
    model/pornstar: span.bgEffect time + div.videoViews). Returns
    (videos, previews) — previews maps viewkey -> data-webm clip URL."""
    videos = []
    previews = {}
    for m in re.finditer(
        r'<li\b[^>]*data-video-vkey="([0-9a-z]+)"[^>]*>.*?</li>',
        section,
        re.S,
    ):
        block = m.group(0)
        vkey = m.group(1)
        title_m = re.search(r'alt="([^"]+)"', block)
        title = _unescape_html(title_m.group(1)).strip() if title_m else ""
        if not title:
            title_m = re.search(
                r'<div class="title">\s*<a[^>]*>(.*?)</a>', block, re.S
            )
            title = (
                _unescape_html(re.sub(r"<[^>]*>", "", title_m.group(1)).strip())
                if title_m
                else ""
            )
        if not title:
            continue
        thumb_m = re.search(
            r'data-poster="(https://[^"]*phncdn[^"]*)"', block
        ) or re.search(r'src="(https://[^"]*phncdn[^"]*)"', block)
        thumb = _unescape_html(thumb_m.group(1)) if thumb_m else ""
        dur_m = re.search(
            r'class="bgEffect time">([^<]+)<', block
        ) or re.search(r'<span class="time">([^<]+)</span>', block)
        duration = dur_m.group(1).strip() if dur_m else ""
        views = 0
        views_m = re.search(
            r'class="videoViews">.*?([\d.,]+)\s*([KM])?<', block, re.S
        ) or re.search(r'<div class="views">\s*([\d.,]+)\s*([KM])?', block)
        if views_m:
            views = _parse_views(
                (views_m.group(1) or "") + (views_m.group(2) or "")
            )
        webm_m = re.search(r'data-webm="([^"]+)"', block)
        if webm_m and "_fb.mp4" in webm_m.group(1):
            previews[vkey] = _unescape_html(webm_m.group(1))
        videos.append(
            {
                "viewkey": vkey,
                "title": title,
                "duration": duration,
                "views": views,
                "rating": 0,
                "thumb": thumb,
                "url": BASE + "/view_video.php?viewkey=" + vkey,
                "publish_date": "",
                "tags": [],
                "categories": [],
                "pornstars": [],
            }
        )
    return videos, previews


def parse_author_list(html):
    """Main video list out of a mobile author page (v0.2.8). Mirror of
    app/lib/ph_parse.dart parseAuthorList: section priority
    mostRecentSection -> mostRecentVideosSection -> uploadedVideosSection
    -> first non-shorties videoList <ul>. Returns (videos, previews).
    Raises ParseError when no list section or no cards are found."""
    candidates = []
    for pattern in (
        r'<ul[^>]*id="mostRecentSection"[^>]*>',
        r'<ul[^>]*id="mostRecentVideosSection"[^>]*>',
        r'<ul[^>]*id="uploadedVideosSection"[^>]*>',
    ):
        section = _balanced_ul(html, pattern)
        if section is not None:
            candidates.append(section)
    if not candidates:
        # Generic fallback: first videoList <ul> that is not the shorties
        # strip (modelShorties__recent__videos).
        for m in re.finditer(
            r'<ul[^>]*class="[^"]*videoList[^"]*"[^>]*>', html
        ):
            if "modelShorties" in m.group(0):
                continue
            section = _balanced_ul(html, re.escape(m.group(0)))
            if section is not None:
                candidates.append(section)
            break
    for section in candidates:
        videos, previews = _parse_author_cards(section)
        if videos:
            return videos, previews
    raise ParseError("author video list not found")


_AUTHOR_ORDERING = {"mostRecent": None, "mostViewed": "mv", "longest": "lg"}
_AUTHOR_PREFIXES = ("/channels/", "/model/", "/users/", "/pornstar/")


def author_videos(path, page=1, ordering="mostRecent"):
    """One author's videos via their mobile profile page (v0.2.8/2.10).
    Mirror of app/lib/ph_parse.dart directAuthorVideos: /model and
    /pornstar use the /videos subpage with ?o=mv/?o=lg server-side
    sorting; /channels and /users list on the profile page (no
    server-side sort — the app sorts client-side). One retry, like
    site_home. Returns {"videos": [...], "previews": {...}, "page": N}."""
    if not path.startswith(_AUTHOR_PREFIXES):
        raise ParseError(f"invalid author path: {path}")
    is_videos_page = path.startswith(("/model/", "/pornstar/"))
    base = BASE + path + "/videos" if is_videos_page else BASE + path
    sort = _AUTHOR_ORDERING.get(ordering) if is_videos_page else None
    url = f"{base}?page={page}" + (f"&o={sort}" if sort else "")
    last = None
    for attempt in range(2):
        try:
            status, body = _get(
                url,
                extra_headers={"User-Agent": MOBILE_UA, "Referer": base + "/"},
            )
            if status != 200:
                raise ParseError(f"author page HTTP {status} for {path}")
            videos, previews = parse_author_list(
                body.decode("utf-8", errors="ignore")
            )
            return {"videos": videos, "previews": previews, "page": page}
        except ParseError as exc:
            last = exc
            if attempt == 0:
                time.sleep(0.5)
    raise last or ParseError("author page failed")


def _verify_hls(url, viewkey):
    """GET the HLS master playlist (~235 bytes). Returns True only if the
    CDN answers 200 with a real playlist. This is the gate that keeps dead
    URLs out of the API response (see video_sources for why it exists).

    Only ev-h is accepted: hv-h verifies (200) from datacenter IPs like
    this server's, but answers 410 Gone from residential/phone IPs, so a
    server-side check cannot vouch for it — the phone's player gets 410
    and fails to start (seen 2026-12-04 on ph630963814327c: backend
    returned hv-h as 'verified', sandbox + phone both got 410)."""
    if "://hv-h." in url:
        return False
    headers = dict(DEFAULT_HEADERS)
    headers["Origin"] = BASE
    headers["Referer"] = BASE + "/view_video.php?viewkey=" + viewkey
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(1024)
            return resp.status == 200 and b"#EXTM3U" in body
    except Exception:
        return False


def _extract_author(html):
    """Current video's author, from the desktop detail page's "about"
    tab (v0.2.8). Mirror of app/lib/ph_parse.dart extractAuthor.

    Anchor: the single `video-detailed-info` block -> `usernameWrap
    clearfix` -> first <a href="/channels|/model|/users|/pornstar/...">.
    Do NOT anchor on `.videoUploaderBlock`: ~77 of those exist and they
    all belong to related video cards. Returns None when the page has
    no author block; the app hides the author row then."""
    info_at = html.find("video-detailed-info")
    if info_at < 0:
        return None
    window = html[info_at : info_at + 8000]
    wrap = re.search(
        r'<div class="usernameWrap clearfix"[^>]*>(.*?)</div>',
        window,
        re.S,
    )
    if not wrap:
        return None
    link = re.search(
        r'<a [^>]*href="(/[^"]+)"[^>]*>(.*?)</a>', wrap.group(1), re.S
    )
    if not link:
        return None
    path = link.group(1)
    if not (
        path.startswith("/channels/")
        or path.startswith("/model/")
        or path.startswith("/users/")
        or path.startswith("/pornstar/")
    ):
        return None
    name = _unescape_html(re.sub(r"<[^>]*>", "", link.group(2)).strip())
    if not name:
        return None
    avatar_url = ""
    av = re.search(
        r'<div class="userAvatar">.*?<img[^>]*src="([^"]+)"', window, re.S
    )
    if av:
        avatar_url = _unescape_html(av.group(1))
    tail = window[wrap.end() :]
    videos_m = re.search(r"<span>([\d.,]+\s*[KM]?)\s*Videos</span>", tail)
    subs_m = re.search(r"<span>([\d.,]+\s*[KM]?)\s*Subscribers</span>", tail)
    return {
        "name": name,
        "path": path,
        "avatarUrl": avatar_url,
        "videosText": (
            f"{videos_m.group(1).strip()} Videos" if videos_m else ""
        ),
        "subscribersText": (
            f"{subs_m.group(1).strip()} Subscribers" if subs_m else ""
        ),
    }


def _extract_tags(html):
    """The video's tags (v0.2.9), from the detail page's `tagsWrapper`:
    <a ... class="... item isTag"><span>NAME</span></a>. Mirror of
    app/lib/ph_parse.dart extractTags. Returns [] when the page has no
    tags block; the app falls back to the list item's tags then."""
    start = html.find("tagsWrapper")
    if start < 0:
        return []
    end = html.find("</div>", start)
    window = html[start:end] if end >= 0 else html[start : start + 10000]
    seen = set()
    tags = []
    for m in re.finditer(
        r'<a[^>]*\bisTag\b[^>]*>\s*<span>([^<]+)</span>', window, re.S
    ):
        name = _unescape_html(m.group(1).strip())
        if name and name not in seen:
            seen.add(name)
            tags.append(name)
        if len(tags) >= 15:
            break
    return tags


def _extract_timeline_sprites(flashvars):
    """Seek-preview sprites (v0.2.10), from flashvars `thumbs` in the
    same detail fetch. Mirror of app/lib/ph_parse.dart
    extractTimelineSprites: samplingFrequency seconds per thumbnail,
    spritePatterns one URL per sheet (800x450 = 5x5 cells of 160x90),
    urlPattern kept as fallback. Returns None when the page has no
    usable thumbs block; the app then shows only the timestamp."""
    thumbs = flashvars.get("thumbs")
    if not isinstance(thumbs, dict):
        return None
    patterns = []
    raw = thumbs.get("spritePatterns")
    if isinstance(raw, list):
        for item in raw:
            url = _unescape_html(str(item))
            if url:
                patterns.append(url)
    url_pattern = _unescape_html(str(thumbs.get("urlPattern") or ""))
    sampling = thumbs.get("samplingFrequency")
    sampling = int(sampling) if isinstance(sampling, (int, float)) else 9
    if not patterns and "{7}" not in url_pattern:
        return None
    if sampling <= 0:
        return None
    return {
        "samplingSeconds": sampling,
        "patterns": patterns,
        "urlPattern": url_pattern,
    }


def _fetch_sources_once(viewkey):
    """One detail-page fetch -> (flashvars, sources list, raw html).
    Raises ParseError if the page is not in the expected shape. The raw
    html is returned so the caller can also parse author/tags from the
    SAME fetch (no extra request per video)."""
    url = BASE + "/view_video.php?viewkey=" + urllib.parse.quote(viewkey)
    status, body = _get(url)
    if status != 200:
        raise ParseError(f"detail page HTTP {status} for {viewkey}")
    html = body.decode("utf-8", errors="ignore")
    flashvars = _extract_flashvars(html)
    defs = flashvars.get("mediaDefinitions") or []
    if not defs:
        raise ParseError("mediaDefinitions empty — page layout changed?")
    sources = []
    for d in defs:
        video_url = d.get("videoUrl", "")
        if not video_url:
            continue
        sources.append(
            {
                "quality": str(d.get("quality", "")),
                "format": d.get("format", ""),
                "url": video_url,
                "width": d.get("width", 0),
                "height": d.get("height", 0),
                "default": bool(d.get("defaultQuality", False)),
            }
        )
    return flashvars, sources, html


def _start_candidate(sources):
    """Fast-start pick (v0.2): the lowest HLS quality that is still >= 480p
    (usually 480p itself). All qualities from one detail-page fetch share
    the same CDN host (verified live 2026-11-22: all four are either ev-h
    or hv-h together), so verifying this one URL validates the whole set
    and the player can upgrade to 1080p afterwards without re-verifying."""
    hls = [s for s in sources if s.get("format") == "hls" and s.get("url")]
    if not hls:
        return None
    at_least_480 = [s for s in hls if (s.get("height") or 0) >= 480]
    if at_least_480:
        return min(at_least_480, key=lambda s: s.get("height") or 0)
    return min(hls, key=lambda s: s.get("height") or 0)


def video_sources(viewkey, max_attempts=10):
    """Fetch the detail page and return playable sources.

    Returns {"viewkey", "title", "duration", "thumb", "sources": [...],
    "author": {...}|None, "tags": [...], "timelineSprites": {...}|None}
    where each source is {"quality", "format", "url", "width", "height",
    "default": bool}. The author/tags/sprites keys match the app's
    VideoDetail.fromJson exactly (app/lib/models.dart): author is
    {"name", "path", "avatarUrl", "videosText", "subscribersText"};
    tags is a list of plain strings; timelineSprites is
    {"samplingSeconds", "patterns", "urlPattern"}. All three are parsed
    from the SAME detail-page fetch as the sources and are optional —
    a page without one yields null/[] and never fails the response.
    /video/get_media entry currently returns [] and is kept only if
    Pornhub ever serves it again.

    RETRY BEHAVIOUR (found 2026-11-22, verified live): Pornhub randomly
    serves one of two HLS URL schemes for the same video:
    - ev-h.phncdn.com ... ?validfrom=&validto=&hash=  -> master.m3u8 200.
    - hv-h.phncdn.com ... ?h=<token>&e=<exp>&f=1     -> master.m3u8 410 Gone
      under every header combination tried (curl/HTTP2, full browser
      headers incl. Origin+Referer, session cookies). Possibly the new
      scheme needs a real browser's TLS fingerprint or a JS-set cookie;
      it may still play in ExoPlayer on a phone — unproven, so it is
      treated as dead. Each attempt re-fetches the detail page until the
      *start* HLS URL verifies with a real playlist GET (only ~235 bytes).
      v0.2: only the start candidate (480p) is verified, not the 1080p
      top URL — the player starts at 480p and upgrades afterwards.
      v0.2.1: attempts run in PARALLEL rounds (2 rounds x 5 concurrent).
      The ev-h share per fetch has dropped to ~20-40% (it was ~50% when
      first measured), so 5 sequential attempts failed ~17-33% of videos;
      10 attempts cut that to ~3-11% and a round takes ~2s instead of ~9s.
      2026-12-04: hv-h is now rejected outright in _verify_hls, not just
      on a failed GET — it verifies (200) from datacenter IPs like this
      server's but 410s from residential/phone IPs, so a server-side
      check cannot vouch for it (ph630963814327c came back hv-h as
      'verified' and the phone's player failed to start). Only ev-h
      is returned; when all 10 attempts are hv-h the call raises and
      the app falls back to its own (phone-side) verification.
    """
    per_round = 5
    rounds = (max_attempts + per_round - 1) // per_round
    last_error = None
    for _round in range(rounds):
        with ThreadPoolExecutor(max_workers=per_round) as pool:
            results = list(pool.map(lambda _: _try_once(viewkey), range(per_round)))
        successes = [p for p, _e in results if p is not None]
        if successes:
            # Prefer the most complete payload: parallel fetches often
            # truncate mid-page (flashvars present, so the HLS verifies,
            # but the later author/tags blocks at ~700 KB are cut off —
            # measured 2026-11-25: 5 parallel fetches gave 2x ~520 KB,
            # 1x ~600 KB, 1x ~700 KB, only 1x full ~1.1 MB). A payload
            # with an author is proof its page was complete. Costs
            # nothing — the round already fetched all attempts.
            for p in successes:
                if p.get("author") is not None:
                    return p
            return successes[0]
        for _p, error in results:
            last_error = error or last_error
    raise ParseError(
        f"no verifiable HLS URL after {max_attempts} attempts: {last_error}"
    )


def _try_once(viewkey):
    """One fetch-and-verify attempt. Returns (payload, None) on success,
    (None, error) on failure. Never raises."""
    try:
        flashvars, sources, html = _fetch_sources_once(viewkey)
    except ParseError as exc:
        return None, exc
    sources.sort(
        key=lambda s: (
            0 if s["format"] == "hls" else 1,
            -(s["height"] or 0),
        )
    )
    start = _start_candidate(sources)
    if start and _verify_hls(start["url"], viewkey):
        return {
            "viewkey": viewkey,
            "title": flashvars.get("video_title", ""),
            "duration": flashvars.get("video_duration", 0),
            "thumb": flashvars.get("image_url", ""),
            "sources": sources,
            "author": _extract_author(html),
            "tags": _extract_tags(html),
            "timelineSprites": _extract_timeline_sprites(flashvars),
        }, None
    host = start["url"].split("/")[2] if start else "none"
    return None, ParseError(f"start HLS URL did not verify (host={host})")
