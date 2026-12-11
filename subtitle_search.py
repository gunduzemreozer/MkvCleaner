"""OpenSubtitles client and standalone, search-only CLI."""

import argparse
import codecs
import io
import json
import os
import re
import struct
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from movie_lookup import MovieMatch, choose_movie, filename_search_terms, find_movies
from ui import _

API_HOST = "api.opensubtitles.com"
USER_AGENT = "MkvCleaner v0.4"
MAX_SUBTITLE_SIZE = 2 * 1024 * 1024
KEY_FILE = Path(__file__).resolve().with_name(".env.local")
KEY_NAME = "OPENSUBTITLES_API_KEY"
MAX_RETRY_WAIT = 5


class SameHostRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if new.scheme != "https" or new.netloc != old.netloc:
            raise RuntimeError(_("OpenSubtitles redirected to an unexpected host."))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_api_key(path: Path) -> str:
    try:
        contents = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        contents = ""
    except (OSError, UnicodeError):
        raise RuntimeError(_("Could not read the project's .env.local file.")) from None

    matches = []
    for line in contents.splitlines():
        if match := re.fullmatch(rf"\s*(?:export\s+)?{KEY_NAME}\s*=\s*(.*?)\s*", line):
            found = re.fullmatch(r"""(?:"([^"]*)"|'([^']*)'|([^\s#]+))(?:\s+#.*)?""", match[1])
            if not found:
                raise ValueError(_("Invalid {0} entry in .env.local.", KEY_NAME))
            matches.append(next(value for value in found.groups() if value is not None))
    if len(matches) > 1:
        raise ValueError(_("{0} appears more than once in .env.local.", KEY_NAME))
    key = matches[0] if matches else os.environ.get(KEY_NAME, "").strip()
    if not re.fullmatch(r"[!-~]+", key):
        raise RuntimeError(_("Set {0} in the project's .env.local file before searching.", KEY_NAME))
    return key


def quota_number(headers, *names: str) -> int | None:
    for name in names:
        value = headers.get(name, "")
        if value.isascii() and value.isdecimal() and len(value) <= 9:
            return int(value)
    return None


def retry_delay(headers, default: int) -> float:
    if (seconds := quota_number(headers, "Retry-After", "ratelimit-reset")) is not None:
        return max(1, seconds)
    if value := headers.get("Retry-After"):
        try:
            when = parsedate_to_datetime(value)
            return max(1, (when - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    return default


@dataclass(frozen=True)
class SubtitleCandidate:
    file_id: int
    release: str
    exact_hash: bool
    hearing_impaired: bool
    downloads: int
    votes: int = 0
    rating: float = 0.0

    @property
    def community_rating(self) -> float:
        return self.rating if self.votes >= 3 else 0.0


def moviehash(path: Path) -> str | None:
    chunk_size = 64 * 1024
    with path.open("rb") as source:
        size = source.seek(0, os.SEEK_END)
        if size < 2 * chunk_size:
            return None
        source.seek(0)
        first = source.read(chunk_size)
        source.seek(-chunk_size, os.SEEK_END)
        last = source.read(chunk_size)
    if len(first) != chunk_size or len(last) != chunk_size:
        raise OSError(_("The movie size changed while calculating its OpenSubtitles fingerprint."))
    total = size + sum(value for (value,) in struct.iter_unpack("<Q", first + last))
    return f"{total & ((1 << 64) - 1):016x}"


def imdb_number(value: str) -> str:
    match = re.fullmatch(r"(?:tt)?0*([1-9][0-9]*)", value.strip().lower())
    if match:
        return match[1]
    raise ValueError(_("Enter an IMDb film ID such as tt15398776."))


def release_type(name: str) -> str | None:
    if re.search(r"\b(?:blu[ ._-]?ray|(?:uhd[ ._-]?)?(?:bd[ ._-]?)?remux|bdrip|brrip)\b", name, re.IGNORECASE):
        return "disc"
    if re.search(r"\bweb[ ._-]?(?:dl|rip)\b", name, re.IGNORECASE):
        return "web"
    return None


def download_text(payload: bytes) -> str:
    try:
        if payload.startswith(b"PK\x03\x04"):
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                entries = [
                    item for item in archive.infolist()
                    if not item.is_dir() and item.filename.casefold().endswith(".srt")
                ]
                if len(entries) != 1 or entries[0].file_size > MAX_SUBTITLE_SIZE:
                    raise ValueError(_("The archive does not contain one usable SRT."))
                with archive.open(entries[0]) as subtitle:
                    payload = subtitle.read(MAX_SUBTITLE_SIZE + 1)
        if len(payload) > MAX_SUBTITLE_SIZE:
            raise ValueError(_("The downloaded subtitle is too large."))
        if payload.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            return payload.decode("utf-32")
        if payload.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            return payload.decode("utf-16")
        text = payload.decode("utf-8-sig")
        if "\x00" in text:
            raise ValueError(_("The downloaded file does not appear to be text."))
        return text
    except (UnicodeError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError(_("The downloaded subtitle is not a readable UTF-8 or Unicode BOM SRT.")) from error


class OpenSubtitles:
    def __init__(self, key_file: Path = KEY_FILE) -> None:
        self.api_key = read_api_key(key_file)
        self.token: str | None = None
        self.host = API_HOST
        self.opener = build_opener(SameHostRedirect())
        self.next_request_at = 0.0
        self.rate_limit: int | None = None
        self.rate_remaining: int | None = None

    def request(self, endpoint: str, *, params: dict | None = None, body: dict | None = None) -> dict:
        url = f"https://{self.host}/api/v1/{endpoint}"
        if params:
            url += "?" + urlencode(sorted(params.items()))
        headers = {"Api-Key": self.api_key, "User-Agent": USER_AGENT, "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        for attempt in range(2):
            wait = self.next_request_at - time.monotonic()
            if wait > MAX_RETRY_WAIT:
                raise RuntimeError(_("OpenSubtitles is rate limited. Try again in about {0:.0f} seconds.", wait))
            if wait > 0:
                time.sleep(wait)
            try:
                with self.opener.open(Request(url, data=data, headers=headers), timeout=15) as response:
                    self.rate_limit = quota_number(response.headers, "x-ratelimit-limit-second", "ratelimit-limit")
                    self.rate_remaining = quota_number(
                        response.headers, "x-ratelimit-remaining-second", "ratelimit-remaining",
                    )
                    if self.rate_remaining == 0:
                        self.next_request_at = time.monotonic() + retry_delay(response.headers, 1)
                    payload = response.read(MAX_SUBTITLE_SIZE + 1)
                    if len(payload) > MAX_SUBTITLE_SIZE:
                        raise ValueError(_("API response exceeded the size limit."))
                    result = json.loads(payload)
            except HTTPError as error:
                with error:
                    if error.code == 429:
                        delay = retry_delay(error.headers, 2)
                        if body is None and attempt == 0 and delay <= MAX_RETRY_WAIT:
                            self.next_request_at = time.monotonic() + delay
                            continue
                        raise RuntimeError(_(
                                               "OpenSubtitles is rate limited (HTTP 429). Try again in about {0:.0f} seconds.",
                                               delay,
                                           )) from None
                    if error.code in (401, 403):
                        raise RuntimeError(_(
                                               "OpenSubtitles rejected {0} (HTTP {1}). Check the API key and consumer settings.",
                                               endpoint, error.code,
                                           )) from None
                    if error.code == 406:
                        raise RuntimeError(_("OpenSubtitles limited {0} (HTTP 406). Check the download allowance.", endpoint)) from None
                    raise RuntimeError(_("OpenSubtitles {0} failed (HTTP {1}).", endpoint, error.code)) from None
            except (URLError, TimeoutError, ValueError):
                raise RuntimeError(_("Could not read the OpenSubtitles {0} response.", endpoint)) from None
            if not isinstance(result, dict):
                raise RuntimeError(_("OpenSubtitles returned an unexpected response."))
            return result

    def login(self) -> None:
        username = os.environ.get("OPENSUBTITLES_USERNAME")
        password = os.environ.get("OPENSUBTITLES_PASSWORD")
        if bool(username) != bool(password):
            raise RuntimeError(_("Set both OpenSubtitles login variables, or leave both unset."))
        if username and password:
            info = self.request("login", body={"username": username, "password": password})
            token = info.get("token")
            if not isinstance(token, str) or not token:
                raise RuntimeError(_("OpenSubtitles login did not return an access token."))
            self.token = token
            if info.get("base_url") == "vip-api.opensubtitles.com":
                self.host = "vip-api.opensubtitles.com"

    def search(self, *, fingerprint: str | None, imdb_id: str | None,
               title: str | None = None, year: int | None = None,
               local_release: str = "", language: str = "tr") -> list[SubtitleCandidate]:
        if not re.fullmatch(r"[a-z]{2}", language):
            raise ValueError(_("OpenSubtitles language must be an ISO 639-1 code."))
        params = {"languages": language, "type": "movie", "foreign_parts_only": "exclude",
                  "ai_translated": "exclude"}
        if fingerprint:
            params["moviehash"] = fingerprint
        if imdb_id:
            params["imdb_id"] = imdb_number(imdb_id)
        elif title:
            params["query"] = title.lower()
            if year:
                params["year"] = year
        else:
            raise ValueError(_("Choose a film title or IMDb ID for subtitle search."))

        candidates = {}
        for row in self.request("subtitles", params=params).get("data", []):
            attributes = row.get("attributes", {})
            files = attributes.get("files") or []
            if (attributes.get("language") != language or attributes.get("foreign_parts_only")
                    or attributes.get("machine_translated") or attributes.get("ai_translated")
                    or len(files) != 1):
                continue
            file_id = files[0].get("file_id")
            if type(file_id) is not int or file_id <= 0:
                continue
            downloads = attributes.get("download_count")
            votes = attributes.get("votes")
            rating = attributes.get("ratings")
            candidates[file_id] = SubtitleCandidate(
                file_id, " ".join(str(attributes.get("release") or "").split()),
                attributes.get("moviehash_match") is True, attributes.get("hearing_impaired") is True,
                downloads if type(downloads) is int else 0,
                votes if type(votes) is int and votes > 0 else 0,
                rating if type(rating) in (int, float) and 0 < rating <= 10 else 0.0,
            )
        preferred_release = release_type(local_release)
        return sorted(
            candidates.values(),
            key=lambda item: (
                not item.exact_hash,
                bool(preferred_release and preferred_release != release_type(item.release)),
                item.hearing_impaired,
                -item.community_rating,
                -item.downloads,
            ),
        )

    def download(self, candidate: SubtitleCandidate) -> tuple[bytes, int | None]:
        result = self.request("download", body={"file_id": candidate.file_id, "sub_format": "srt"})
        link = result.get("link")
        if not isinstance(link, str) or urlsplit(link).scheme != "https" or not urlsplit(link).hostname:
            raise RuntimeError(_("OpenSubtitles did not return a usable HTTPS download link."))
        try:
            with urlopen(Request(link, headers={"User-Agent": USER_AGENT}), timeout=20) as response:
                payload = response.read(MAX_SUBTITLE_SIZE + 1)
        except (URLError, TimeoutError):
            raise RuntimeError(_("Could not fetch the subtitle file from OpenSubtitles.")) from None
        remaining = result.get("remaining")
        return payload, remaining if type(remaining) is int else None


def resolve_movie_identity(movie: Path) -> tuple[str, int | None, MovieMatch | None]:
    if not movie.is_file():
        raise ValueError(_("MKV file not found: {0}", movie))
    title, year = filename_search_terms(movie.stem)
    if not title:
        raise ValueError(_("Could not read a film title from the file name."))
    label = f"{title} ({year})" if year else title
    print(_("Looking up {0} on Wikipedia and Wikidata...", label), flush=True)
    try:
        matches = find_movies(title, year)
    except (OSError, ValueError):
        print(_("Wikimedia lookup failed. Searching OpenSubtitles by title and year."))
        matches = []

    match = None
    if matches:
        normalized = re.sub(r"[\W_]+", " ", title.casefold()).strip()
        if len(matches) == 1 and normalized == re.sub(r"[\W_]+", " ", matches[0].title.casefold()).strip():
            match = matches[0]
        else:
            if not sys.stdin.isatty():
                raise ValueError(_("Film identity is uncertain. Run in a terminal to choose a match."))
            match = choose_movie(matches)
            if match is None:
                raise ValueError(_("Search cancelled before choosing a film."))

    return title, year, match


def file_search_parameters(
    movie: Path, imdb_id: str | None = None,
    *, identity: tuple[str, int | None, MovieMatch | None] | None = None,
    use_fingerprint: bool = True,
) -> dict:
    if not movie.is_file():
        raise ValueError(_("MKV file not found: {0}", movie))
    if imdb_id:
        return {"fingerprint": moviehash(movie) if use_fingerprint else None, "imdb_id": imdb_id, "local_release": movie.name}
    title, year, match = identity if identity is not None else resolve_movie_identity(movie)

    if match and match.imdb_id:
        print(f"Film: {match.title} ({match.year or _('year unknown')}) | IMDb: {match.imdb_id}")
    else:
        print(_("No IMDb ID confirmed. Results will be based on title and file fingerprint.") if use_fingerprint else _("No IMDb ID confirmed. Results will be based on title and year."))
    return {
        "fingerprint": moviehash(movie) if use_fingerprint else None,
        "imdb_id": match.imdb_id if match else None,
        "title": match.title if match else title,
        "year": match.year if match else year,
        "local_release": movie.name,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=_("List OpenSubtitles results for an MKV file or IMDb film ID."))
    parser.add_argument("source", help=_("Path to an MKV file, or an IMDb film ID such as tt15398776"))
    parser.add_argument("--language", choices=("tr", "en"), action="append", help=_("Default: search both tr and en"))
    parser.add_argument("--limit", type=int, default=3, help=_("Maximum results printed per language (default: 3)"))
    args = parser.parse_args()
    if args.limit < 0:
        parser.error(_("--limit cannot be negative."))
    try:
        movie = Path(args.source)
        if movie.suffix.lower() == ".mkv":
            search = file_search_parameters(movie)
        else:
            search = {"fingerprint": None, "imdb_id": imdb_number(args.source)}
        client = OpenSubtitles()
        for language in dict.fromkeys(args.language or ("tr", "en")):
            candidates = client.search(**search, language=language)
            print(_("{0}: {1} matching results on the first page.", language, len(candidates)))
            for candidate in candidates[:args.limit]:
                description = candidate.release or _("(release name unavailable)")
                hash_label = _(" | File fingerprint match") if candidate.exact_hash else ""
                rating_label = _(" | {0:g}/10 ({1} votes)", candidate.rating, candidate.votes) if candidate.rating and candidate.votes else ""
                print(_(
                    "  {0} | {1} | {2} downloads{3}{4}",
                    candidate.file_id, description, candidate.downloads, rating_label, hash_label,
                ))
            if client.rate_remaining is not None and client.rate_limit is not None:
                print(_("  API requests remaining in the current window: {0}/{1}", client.rate_remaining, client.rate_limit))
        return 0
    except EOFError:
        print(_("Error: Search cancelled before choosing a film."), file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        print(_("Error: {0}", error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
