import json
import re
from dataclasses import dataclass
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from languages import normalize_language
from ui import _

_YEAR = re.compile(r"(?<!\d)(?:18[89]\d|19\d{2}|20\d{2})(?!\d)")
_RELEASE_TAG = re.compile(
    r"\b(?:[1248]k|\d{3,4}[pi]|uhd|blu[ -]?ray|web[ -]?(?:dl|rip)|"
    r"remux|hdr(?:10)?|dvdrip|x26[45]|hevc)\b",
    re.IGNORECASE,
)
_FILM_TYPES = {"Q11424", "Q24869", "Q506240"}  # Film, feature film, television film


@dataclass(frozen=True)
class MovieMatch:
    entity_id: str
    title: str
    year: int | None
    description: str
    original_language_ids: tuple[str, ...] = ()
    imdb_id: str | None = None

    @property
    def filename(self) -> str:
        title = self.title.replace(":", " - ")
        title = " ".join(re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title).split()).rstrip(".")
        return f"{title} ({self.year}).mkv" if self.year else f"{title}.mkv"


def filename_search_terms(stem: str) -> tuple[str, int | None]:
    # Numeric library prefixes and release descriptors are often absent from the film title.
    title = re.sub(r"^\d+[_.-]+(?=\s*[^\W\d_])", "", stem)
    title = re.sub(r"\[[^\]]*\]", " ", title).replace("_", " ").replace(".", " ")
    tag = _RELEASE_TAG.search(title)
    if tag:
        title = title[:tag.start()]
    years = [
        match for match in _YEAR.finditer(title)
        if title[:match.start()].strip(" ()-")  # A leading year may itself be the title.
    ]
    if years:
        year = years[-1]
        return title[:year.start()].strip(" ()-"), int(year[0])
    return title.strip(" ()-"), None


def wikimedia_request(endpoint: str, **params) -> dict:
    url = f"https://{endpoint}/w/api.php?{urlencode({'format': 'json', 'formatversion': 2, **params})}"
    request = Request(url, headers={"User-Agent": "MkvCleaner/0.4 (interactive film title lookup)"})
    with urlopen(request, timeout=8) as response:
        result = json.load(response)
    if not isinstance(result, dict) or "error" in result:
        raise ValueError(_("Wikimedia returned an invalid search response."))
    return result


def claim_values(entity: dict, prop: str) -> list:
    return [
        value["value"]
        for entry in entity.get("claims", {}).get(prop, [])
        if entry.get("rank") != "deprecated"
        and (value := entry.get("mainsnak", {}).get("datavalue"))
    ]


def find_movies(title: str, year: int | None) -> list[MovieMatch]:
    wiki = "ru.wikipedia.org" if re.search(r"[А-Яа-яЁё]", title) else "en.wikipedia.org"
    search_params = {
        "action": "query", "generator": "search", "gsrnamespace": 0, "gsrlimit": 8,
        "prop": "pageprops", "ppprop": "wikibase_item",
    }
    phrase = title.replace('"', " ")
    pages = wikimedia_request(
        wiki, gsrsearch=f'intitle:"{phrase}"', **search_params,
    ).get("query", {}).get("pages", [])
    if not pages:
        pages = wikimedia_request(
            wiki, gsrsearch=title, **search_params,
        ).get("query", {}).get("pages", [])
    ids = [
        item_id for page in sorted(pages, key=lambda page: page.get("index", 0))
        if re.fullmatch(r"Q\d+", item_id := page.get("pageprops", {}).get("wikibase_item", ""))
    ]
    if not ids:
        return []
    records = wikimedia_request(
        "www.wikidata.org", action="wbgetentities", ids="|".join(dict.fromkeys(ids)),
        languages="en", props="claims|labels|descriptions",
    ).get("entities", {})

    matches = []
    for item_id in dict.fromkeys(ids):
        entity = records.get(item_id, {})
        if not _FILM_TYPES.intersection(value.get("id") for value in claim_values(entity, "P31")):
            continue
        english_titles = [
            value.get("text") for value in claim_values(entity, "P1476")
            if value.get("language") == "en" and value.get("text")
        ]
        english_label = entity.get("labels", {}).get("en", {}).get("value")
        english_title = english_titles[0] if english_titles else english_label
        if not english_title:
            continue
        release_years = [
            int(match[1]) for value in claim_values(entity, "P577")
            if (match := re.match(r"^\+(\d{4})-", value.get("time", "")))
        ]
        release_year = min(release_years, default=None)
        if year is not None and release_year != year:
            continue
        description = entity.get("descriptions", {}).get("en", {}).get("value", "")
        original_language_ids = tuple(dict.fromkeys(
            value["id"] for value in claim_values(entity, "P364")
            if re.fullmatch(r"Q\d+", value.get("id", ""))
        ))
        imdb_id = next(
            (value for value in claim_values(entity, "P345")
             if isinstance(value, str) and re.fullmatch(r"tt[0-9]+", value)),
            None,
        )
        matches.append(MovieMatch(item_id, english_title, release_year, description, original_language_ids, imdb_id))
    return matches


def lookup_original_languages(movie: MovieMatch) -> tuple[str, ...]:
    if not movie.original_language_ids:
        print(_("Wikidata has no original-language entry for this film."))
        return ()
    try:
        entities = wikimedia_request(
            "www.wikidata.org", action="wbgetentities", ids="|".join(movie.original_language_ids),
            languages="en", props="claims|labels",
        ).get("entities", {})
    except (OSError, ValueError):
        print(_("Could not read the original languages from Wikidata."))
        return ()

    labels = []
    codes = []
    for entity_id in movie.original_language_ids:
        entity = entities.get(entity_id, {})
        label = entity.get("labels", {}).get("en", {}).get("value", entity_id)
        code = next(
            (normalized for prop in ("P218", "P219", "P220")
             for value in claim_values(entity, prop) if (normalized := normalize_language(value))),
            None,
        )
        labels.append(f"{label} ({code})" if code else label)
        if code:
            codes.append(code)
    print(_("Original languages listed by Wikidata: ") + ", ".join(labels))
    return tuple(dict.fromkeys(codes))


def select_movie(stem: str) -> MovieMatch | None:
    title, year = filename_search_terms(stem)
    print(_("Online title lookup sends the search title to Wikipedia and matching IDs to Wikidata."))
    value = input(_("Search title [{0}] (or 'skip'): ", title)).strip()
    if value.lower() == "skip":
        return None
    title = value or title
    if not title:
        return None

    while True:
        value = input(_("Release year [{0}] (or 'any'): ", year or 'any')).strip()
        if not value:
            break
        if value.lower() == "any":
            year = None
            break
        if re.fullmatch(r"[0-9]{4}", value):
            year = int(value)
            break
        print(_("Enter a four-digit year or 'any'."))

    try:
        matches = find_movies(title, year)
    except (OSError, ValueError):
        print(_("Could not reach Wikimedia or read the lookup response."))
        return None
    if not matches:
        print(_("No film matched the search title and year."))
        return None

    return choose_movie(matches)


def choose_movie(matches: list[MovieMatch]) -> MovieMatch | None:
    for index, match in enumerate(matches, 1):
        print(f"[{index}] {match.title} ({match.year or _('year unknown')})"
              f" - {match.description} - https://www.wikidata.org/wiki/{match.entity_id}")
    choices = {str(index): match for index, match in enumerate(matches, 1)}
    while True:
        value = input(_("Choose a film number (Enter to skip online results): ")).strip()
        if not value:
            return None
        if value in choices:
            return choices[value]
        print(_("Choose a listed film number or press Enter."))


def select_movie_filename(movie: MovieMatch | None) -> str:
    if movie is None:
        return input(_("Output file name (Enter to keep the default): ")).strip()
    return input(_("Output file name [{0}]: ", movie.filename)).strip() or movie.filename
