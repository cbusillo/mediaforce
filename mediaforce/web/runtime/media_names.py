import re
from collections import defaultdict
from collections.abc import Iterable
from pathlib import PurePosixPath

from mediaforce.library.movie_workflow import classify_movie_path, infer_edition_label

EPISODE_NUMBER = re.compile(r"s(\d+)e(\d+)", re.IGNORECASE)
_RELEASE_TAG = re.compile(
    r"(?<!\w)(?:\d{3,4}[pi]|[468]k|uhd|blu[- ]?ray|bdrip|web[- ]?(?:rip|dl)|remux|"
    r"[hx] ?26[45]|hevc|avc|av1|truehd|e?ac3|dts|aac\d*|ddp?\d+|\d+bit)(?![a-z0-9])", re.IGNORECASE,
)


def _readable_stem(stem: str) -> str:
    words = stem.replace(".", " ").replace("_", " ")
    title, *technical = _RELEASE_TAG.split(words, maxsplit=1)
    if technical:
        title = re.sub(r"\bPROPER[ ._-]*$", "", title, flags=re.IGNORECASE)
    return " ".join(title.split()).rstrip(" -([")


def media_file_name(rel_path: str, media_type: str) -> str:
    path = PurePosixPath(rel_path)
    stem = _readable_stem(path.stem)
    if media_type == "tv":
        if episode := EPISODE_NUMBER.search(path.stem):
            show = path.parts[1] if len(path.parts) > 2 else _readable_stem(path.stem[:episode.start()])
            return f"{show}, Season {int(episode[1])}, Episode {int(episode[2])}".lstrip(", ")
        if len(path.parts) >= 3:
            return ", ".join(part for part in (*path.parts[1:-1], stem) if part)
    fallback = path.parent.name if len(path.parts) > 2 else "Untitled video"
    if media_type != "movie" or len(path.parts) < 2:
        return stem or fallback
    movie = classify_movie_path(rel_path, root=path.parts[0])
    if movie is None or movie.scope_mode == "single_file":
        return stem or fallback
    title = movie.title
    if movie.extra_category or movie.role == "uncertain":
        base = re.sub(r"\s*\((\d{4})\)$", r" \1", title)
        detail = stem.removeprefix(base).strip(" -")
        category = movie.extra_category
        if category and detail.casefold() in {category.casefold(), "extra"}:
            detail = ""
        parts = [title, category, detail]
        return ", ".join(part for part in parts if part)
    edition = movie.edition_label or infer_edition_label(path.stem.replace(".", " ").replace("_", " "))
    return f"{title}, {edition}" if edition and edition.casefold() not in title.casefold() else title


def distinct_media_names(paths: Iterable[str], media_type: str) -> dict[str, str]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in paths:
        by_name[media_file_name(path, media_type)].append(path)
    return {path: name if len(members) == 1 else f"{name}, file {index}"
            for name, members in by_name.items() for index, path in enumerate(sorted(members), 1)}
