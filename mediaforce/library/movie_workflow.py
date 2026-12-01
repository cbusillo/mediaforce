from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from typing import Any, Literal, Mapping

MovieRole = Literal["feature", "extra", "uncertain"]
MovieScopeMode = Literal["single_file", "title_folder"]

_EXTRA_DIRECTORIES = {
    "behindthescenes": "Behind the scenes",
    "bonus": "Bonus",
    "bonusfeatures": "Bonus features",
    "deletedscenes": "Deleted scenes",
    "extras": "Extras",
    "featurettes": "Featurettes",
    "interviews": "Interviews",
    "samples": "Samples",
    "shorts": "Shorts",
    "trailers": "Trailers",
}
_EXTRA_NAME_PATTERNS = (
    (re.compile(r"(?:^|[-_.\s])behind[-_.\s]*the[-_.\s]*scenes?$", re.IGNORECASE), "Behind the scenes"),
    (re.compile(r"(?:^|[-_.\s])bonus(?:[-_.\s]*features?)?$", re.IGNORECASE), "Bonus features"),
    (re.compile(r"(?:^|[-_.\s])deleted[-_.\s]*scenes?$", re.IGNORECASE), "Deleted scenes"),
    (re.compile(r"(?:^|[-_.\s])featurettes?$", re.IGNORECASE), "Featurettes"),
    (re.compile(r"(?:^|[-_.\s])interviews?$", re.IGNORECASE), "Interviews"),
    (re.compile(r"(?:^|[-_.\s])samples?$", re.IGNORECASE), "Samples"),
    (re.compile(r"(?:^|[-_.\s])shorts?$", re.IGNORECASE), "Shorts"),
    (re.compile(r"(?:^|[-_.\s])trailers?$", re.IGNORECASE), "Trailers"),
)
_EXTRA_TOKEN_SEQUENCES = (
    (("behind", "the", "scenes"), "Behind the scenes"),
    (("bonus", "features"), "Bonus features"),
    (("deleted", "scenes"), "Deleted scenes"),
    (("bonus",), "Bonus features"),
    (("extra",), "Extras"),
    (("extras",), "Extras"),
    (("featurette",), "Featurettes"),
    (("featurettes",), "Featurettes"),
    (("interview",), "Interviews"),
    (("interviews",), "Interviews"),
    (("sample",), "Samples"),
    (("samples",), "Samples"),
    (("short",), "Shorts"),
    (("shorts",), "Shorts"),
    (("trailer",), "Trailers"),
    (("trailers",), "Trailers"),
)
_EDITION_PATTERNS = (
    (re.compile(r"\bdirector'?s\s+cut\b", re.IGNORECASE), "Director's Cut"),
    (re.compile(r"\btheatrical(?:\s+cut)?\b", re.IGNORECASE), "Theatrical Cut"),
    (re.compile(r"\bextended(?:\s+cut|\s+edition)?\b", re.IGNORECASE), "Extended Edition"),
    (re.compile(r"\bfinal\s+cut\b", re.IGNORECASE), "Final Cut"),
    (re.compile(r"\bunrated\b", re.IGNORECASE), "Unrated Edition"),
    (re.compile(r"\bspecial\s+edition\b", re.IGNORECASE), "Special Edition"),
    (re.compile(r"\bremaster(?:ed)?\b", re.IGNORECASE), "Remastered"),
)
_TITLE_YEAR_SUFFIX = re.compile(r"\s*[([{](?:18|19|20)\d{2}[)\]}]\s*$")


def _tag_pattern(*alternatives: str) -> re.Pattern[str]:
    tags = "|".join(alternatives)
    return re.compile(r"(?<![^\W_])(?P<tag>" + tags + r")(?![^\W_])", re.IGNORECASE)


_STEREO_PROJECTION = r"(?:lr|sbs|tb)[ ._-](?:180|360)|(?:180|360)[ ._-](?:lr|sbs|tb)"
_ENCODE_TAG = (r"\d{3,4}[pi]|uhd|blu[- ]?ray|bdrip|web[- ]?(?:rip|dl)|remux|"
               r"[hx] ?26[45]|hevc|avc|av1|truehd|e?ac3|dts|aac\d{0,2}|ddp?\d{1,2}|\d{1,2}bit")
_RELEASE_TAG = _tag_pattern(_ENCODE_TAG, r"[468]k", _STEREO_PROJECTION)
_ENCODE_MARKER = _tag_pattern(_ENCODE_TAG)
_VR_TAG = _tag_pattern(_ENCODE_TAG, _STEREO_PROJECTION, r"\d{3,5}[x×]\d{3,5}|\d{2,3}(?:\.\d{1,3})?fps|[2-9]k|3d|oculus(?:[ ._-]?rift)?|uhq")


def without_vr_suffix(name: str) -> str:
    start = len(name)
    has_format = False
    for tag in reversed(list(_VR_TAG.finditer(name))):
        if name[tag.end():start].strip(" ._-()[]"):
            break
        word = tag["tag"].casefold()
        if tag.start() == 0 and word in {"oculus", "3d"}:
            break
        start = tag.start()
        has_format = has_format or word != "3d"
    return name[:start].rstrip(" ._-([") if has_format else name


def readable_media_stem(stem: str, *, vr: bool = False) -> str:
    words = stem.replace(".", " ").replace("_", " ")
    release = _ENCODE_MARKER if vr else _RELEASE_TAG
    if technical := release.search(words):
        stem = re.sub(r"(?<![^\W_])PROPER[ ._-]*$", "", stem[:technical.start()], flags=re.IGNORECASE)
    if vr:
        stem = without_vr_suffix(stem)
    return " ".join(stem.replace(".", " ").replace("_", " ").split()).rstrip(" -([")



@dataclass(frozen=True, slots=True)
class MovieMembership:
    rel_path: str
    root: str
    title_prefix: str
    title: str
    scope_mode: MovieScopeMode
    role: MovieRole
    label: str
    edition_label: str | None = None
    extra_category: str | None = None

    def display_name(self, stem: str) -> str:
        if self.scope_mode == "single_file":
            return stem or "Untitled video"
        if self.extra_category or self.role == "uncertain":
            base = _TITLE_YEAR_SUFFIX.sub("", self.title)
            year = self.title[len(base):].strip(" ()[]{}")
            prefix = re.escape(base) + (rf"(?:\s+{year})?" if year else "")
            detail = re.sub(rf"^{prefix}(?=\W|$)", "", stem, flags=re.IGNORECASE).strip(" -")
            if self.extra_category and detail.casefold().rstrip("s") == self.extra_category.casefold().rstrip("s"):
                detail = ""
            return ", ".join(part for part in (self.title, self.extra_category, detail) if part)
        edition = self.edition_label or infer_edition_label(self.label.replace(".", " ").replace("_", " "))
        if edition and edition.casefold() not in self.title.casefold():
            return f"{self.title}, {edition}"
        return self.title

    def to_payload(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "prefix": self.rel_path,
            "root": self.root,
            "title_prefix": self.title_prefix,
            "title": self.title,
            "scope_mode": self.scope_mode,
            "role": self.role,
            "label": self.label,
            "edition_label": self.edition_label,
            "extra_category": self.extra_category,
        }


def missing_movie_state(roles: Iterable[str | None], requested: bool) -> Literal["extras_only", "movie_requested"] | None:
    if set(roles) != {"extra"}:
        return None
    return "movie_requested" if requested else "extras_only"


def classify_movie_path(rel_path: str, *, root: str) -> MovieMembership | None:
    normalized = str(rel_path or "").strip().strip("/")
    parts = PurePosixPath(normalized).parts
    if len(parts) < 2 or parts[0] != root:
        return None
    file_name = parts[-1]
    file_label = PurePosixPath(file_name).stem or file_name
    if len(parts) == 2:
        return MovieMembership(
            rel_path=normalized,
            root=root,
            title_prefix=normalized,
            title=file_label,
            scope_mode="single_file",
            role="feature",
            label=file_label,
            edition_label=infer_edition_label(file_label),
        )

    title = parts[1]
    title_prefix = "/".join(parts[:2])
    relative_parts = parts[2:]
    for directory in relative_parts[:-1]:
        category = _EXTRA_DIRECTORIES.get(_normalized_token(directory))
        if category:
            return MovieMembership(
                rel_path=normalized,
                root=root,
                title_prefix=title_prefix,
                title=title,
                scope_mode="title_folder",
                role="extra",
                label=file_label,
                extra_category=category,
            )
    extra_category = infer_extra_category(file_label, title=title)
    if extra_category is not None:
        return MovieMembership(
            rel_path=normalized,
            root=root,
            title_prefix=title_prefix,
            title=title,
            scope_mode="title_folder",
            role="extra",
            label=file_label,
            extra_category=extra_category,
        )
    if len(relative_parts) == 1:
        return MovieMembership(
            rel_path=normalized,
            root=root,
            title_prefix=title_prefix,
            title=title,
            scope_mode="title_folder",
            role="feature",
            label=file_label,
            edition_label=infer_edition_label(file_label),
        )
    return MovieMembership(
        rel_path=normalized,
        root=root,
        title_prefix=title_prefix,
        title=title,
        scope_mode="title_folder",
        role="uncertain",
        label=file_label,
    )


def movie_item_included(
        membership: MovieMembership,
        policy: Mapping[str, Any],
        *,
        explicit_exact: bool,
) -> tuple[bool, str | None]:
    if explicit_exact or membership.role == "feature":
        return True, None
    if membership.role == "extra" and str(policy.get("extras") or "exclude") == "include":
        return True, None
    if membership.role == "extra":
        return False, "Extras are excluded from title-wide processing by this movie library policy."
    return False, "This nested movie file needs an explicit exact-file action before processing."


def infer_edition_label(value: str) -> str | None:
    tagged = re.search(r"\{edition[-_: ]+([^}]+)\}", value, re.IGNORECASE)
    if tagged is not None:
        label = tagged.group(1).strip(" -_:")
        if label:
            return label
    for pattern, label in _EDITION_PATTERNS:
        if pattern.search(value):
            return label
    return None


def infer_extra_category(value: str, *, title: str | None = None) -> str | None:
    tokens = _tokens(value)
    if title:
        title_tokens = _tokens(_TITLE_YEAR_SUFFIX.sub("", title))
        if tokens[:len(title_tokens)] == title_tokens:
            tokens = tokens[len(title_tokens):]
    for sequence, category in _EXTRA_TOKEN_SEQUENCES:
        width = len(sequence)
        if any(tuple(tokens[index:index + width]) == sequence for index in range(len(tokens) - width + 1)):
            return category
    candidate = " ".join(tokens)
    for pattern, category in _EXTRA_NAME_PATTERNS:
        if pattern.search(candidate):
            return category
    return None


def _normalized_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _tokens(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", value.lower())
