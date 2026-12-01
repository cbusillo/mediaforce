import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Mapping, Protocol

from sqlalchemy import and_, exists, literal, or_, select, true, union_all

from mediaforce.core.db import DBClient
from mediaforce.core.db_tables import library_items
from mediaforce.library.item_presence import LIBRARY_ITEM_PRESENT
from mediaforce.library.movie_workflow import classify_movie_path, readable_media_stem, without_vr_suffix

ScopeDomain = Literal["tv", "movie", "other"]
ScopeKind = Literal[
    "library_root",
    "tv_series",
    "tv_season",
    "movie_title",
    "movie_file",
    "media_folder",
    "media_file",
]
ScopeMatch = Literal["exact_item", "descendants"]
ScopeGroup = tuple[str, str, str, str]


EPISODE_NUMBER = re.compile(r"s(\d+)e(\d+)", re.IGNORECASE)


def _folder_title(name: str, domain: str) -> str:
    if domain == "other":
        return without_vr_suffix(name) or "Untitled folder"
    return name


def media_file_name(rel_path: str, media_type: str) -> str:
    path = PurePosixPath(rel_path)
    stem = readable_media_stem(path.stem, vr=media_type == "other")
    if media_type == "tv":
        if episode := EPISODE_NUMBER.search(path.stem):
            show = path.parts[1] if len(path.parts) > 2 else readable_media_stem(path.stem[:episode.start()])
            return f"{show}, Season {int(episode[1])}, Episode {int(episode[2])}".lstrip(", ")
        if len(path.parts) >= 3:
            return ", ".join(part for part in (*path.parts[1:-1], stem) if part)
    fallback = _folder_title(path.parent.name, media_type) if len(path.parts) > 2 else "Untitled video"
    if media_type != "movie" or len(path.parts) < 2:
        return stem or fallback
    movie = classify_movie_path(rel_path, root=path.parts[0])
    return movie.display_name(stem) if movie else stem or fallback


def distinct_media_names(paths: Iterable[str], media_type: str, folders: frozenset[str] = frozenset()) -> dict[str, str]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in paths:
        by_name[media_file_name(path, media_type)].append(path)
    for folder in folders:
        by_name[_folder_title(PurePosixPath(folder).name, media_type)].append(folder)
    names = {}
    for name, members in by_name.items():
        if len(members) == 1:
            names[members[0]] = name
            continue
        if media_type != "other":
            versions = {}
            for path in members:
                match = re.search(r"(?i)(?<![a-z0-9])(720p|1080[pi]|2160p|4k)(?![a-z0-9])", PurePosixPath(path).stem)
                if match:
                    versions[path] = "4K" if match[1].lower() in {"2160p", "4k"} else match[1].lower()
            if len(set(versions.values())) == len(members):
                names.update({path: f"{name}, {version} copy" for path, version in versions.items()})
                continue
        for kind, copies in (("folder", folders.intersection(members)), ("file", set(members).difference(folders))):
            for index, path in enumerate(sorted(copies), 1):
                suffix = f"{kind} {index}" if len(copies) > 1 else kind
                names[path] = f"{name}, {suffix}"
    return names


class CatalogName(Protocol):
    def __call__(self, path: str, *, folder: bool = False) -> str: ...


_request_names: ContextVar[tuple[DBClient, CatalogName] | None] = ContextVar("catalog_media_names", default=None)


@contextmanager
def file_name_snapshot(connection: DBClient, library_types: Mapping[str, str]) -> Iterator[None]:
    token = _request_names.set((connection, catalog_media_names(connection, library_types)))
    try:
        yield
    finally:
        _request_names.reset(token)


def catalog_media_names(connection: DBClient, library_types: Mapping[str, str]) -> CatalogName:
    snapshot = _request_names.get()
    if snapshot is not None and snapshot[0] is connection:
        return snapshot[1]

    @cache
    def sibling_names(prefix: str, domain: str) -> dict[str, str]:
        scope = scope_descendant_filter(library_items.c.rel_path, prefix) if "/" in prefix else library_items.c.parent_dir == prefix
        paths = connection.scalars(select(library_items.c.rel_path).where(LIBRARY_ITEM_PRESENT, scope))
        if domain == "other" and "/" not in prefix:
            parents = connection.scalars(select(library_items.c.parent_dir).distinct().where(
                library_items.c.media_root == prefix, LIBRARY_ITEM_PRESENT, library_items.c.parent_dir != prefix,
            ))
            folders = frozenset("/".join(parent.split("/", 2)[:2]) for parent in parents)
            return distinct_media_names(paths, domain, folders)
        return distinct_media_names(paths, domain)

    def name(path: str, *, folder: bool = False) -> str:
        root, _, member = path.partition("/")
        domain = _scope_domain(root, library_types)
        if folder and (domain != "other" or not member or "/" in member):
            return _folder_title(PurePosixPath(path).name, domain)
        if domain in {"movie", "other"}:
            prefix = f"{root}/{member.partition('/')[0]}" if "/" in member else root
            labels = sibling_names(prefix, domain)
            if path in labels:
                return labels[path]
        return _folder_title(PurePosixPath(path).name, domain) if folder else media_file_name(path, domain)

    return name


def logical_library_rel_path(root: str, root_path: Path, item_path: Path) -> PurePosixPath:
    relative_path = item_path.relative_to(root_path)
    return PurePosixPath(root, *relative_path.parts)


class MediaScopeConflict(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class MediaScope:
    prefix: str
    root: str
    domain: ScopeDomain
    kind: ScopeKind
    match: ScopeMatch
    title: str
    subtitle: str
    scope_label: str
    parent_prefix: str | None = None
    parent_title: str | None = None

    def display_title(self, name: CatalogName) -> str:
        if self.match == "exact_item":
            return name(self.prefix)
        if self.kind == "media_folder":
            return name(self.prefix, folder=True)
        return self.title

    def for_display(self, name: CatalogName) -> "MediaScope":
        parent = self.parent_title
        parent_prefix = self.parent_prefix
        if self.domain == "other" and parent_prefix is not None and parent_prefix != self.root:
            parent = name(parent_prefix, folder=True)
        return replace(self, title=self.display_title(name), parent_title=parent)

    def includes(self, rel_path: str) -> bool:
        return path_matches_scope(rel_path, self)

    def group_tuple(self) -> ScopeGroup:
        return self.prefix, self.title, self.subtitle, self.scope_label

    def to_payload(self) -> dict[str, object]:
        parent = None
        if self.parent_prefix is not None:
            parent = {
                "prefix": self.parent_prefix,
                "title": self.parent_title or self.parent_prefix,
            }
        return {
            "schema_version": 1,
            "prefix": self.prefix,
            "root": self.root,
            "domain": self.domain,
            "kind": self.kind,
            "match": self.match,
            "title": self.title,
            "subtitle": self.subtitle,
            "scope_label": self.scope_label,
            "parent": parent,
        }


def normalize_scope_prefix(prefix: str) -> str:
    return str(prefix or "").strip().strip("/")


def media_group_scope_for_rel_path(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> MediaScope | None:
    normalized = normalize_scope_prefix(rel_path)
    parts = PurePosixPath(normalized).parts
    if len(parts) < 2:
        return None
    domain = _scope_domain(parts[0], library_types)
    if domain == "tv" and len(parts) >= 4:
        return media_scope_from_prefix("/".join(parts[:3]), match="descendants", library_types=library_types)
    if domain == "tv" and len(parts) == 3:
        return media_scope_from_prefix(normalized, match="exact_item", library_types=library_types)
    if len(parts) == 2:
        return media_scope_from_prefix(normalized, match="exact_item", library_types=library_types)
    return media_scope_from_prefix("/".join(parts[:2]), match="descendants", library_types=library_types)


def tv_series_scope_for_rel_path(
        rel_path: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> MediaScope | None:
    normalized = normalize_scope_prefix(rel_path)
    parts = PurePosixPath(normalized).parts
    if len(parts) < 3 or _scope_domain(parts[0], library_types) != "tv":
        return None
    return media_scope_from_prefix(
        "/".join(parts[:2]),
        match="descendants",
        library_types=library_types,
    )


def media_scope_from_prefix(
        prefix: str,
        *,
        match: ScopeMatch,
        library_types: Mapping[str, str] | None = None,
) -> MediaScope:
    normalized = normalize_scope_prefix(prefix)
    parts = PurePosixPath(normalized).parts
    root = parts[0] if parts else ""
    domain = _scope_domain(root, library_types)
    root_title = _root_title(root)
    title = root_title if root else "Library"
    subtitle = "Library"
    scope_label = "Library"
    kind: ScopeKind = "library_root"
    parent_prefix: str | None = None
    parent_title: str | None = None

    if match == "exact_item":
        item_name = parts[-1] if parts else normalized
        title = (PurePosixPath(item_name).stem or item_name) if domain == "tv" else media_file_name(normalized, domain)
        subtitle = root_title if root else "Library"
        scope_label = "Title" if domain == "movie" and len(parts) == 2 else "File"
        kind = "movie_file" if domain == "movie" and len(parts) == 2 else "media_file"
        if len(parts) > 1:
            parent_prefix = "/".join(parts[:-1])
            parent_title = parts[-2].title() if len(parts) == 2 else _folder_title(parts[-2], domain)
    elif domain == "tv" and len(parts) == 3:
        title = f"{parts[1]} · {parts[2]}"
        subtitle = parts[1]
        scope_label = "Season"
        kind = "tv_season"
        parent_prefix = "/".join(parts[:2])
        parent_title = parts[1]
    elif domain == "tv" and len(parts) > 3:
        title = parts[-1]
        subtitle = parts[-2]
        scope_label = "Folder"
        kind = "media_folder"
        parent_prefix = "/".join(parts[:-1])
        parent_title = parts[-2]
    elif domain == "tv" and len(parts) >= 2:
        normalized = "/".join(parts[:2])
        title = parts[1]
        subtitle = "TV series"
        scope_label = "Series"
        kind = "tv_series"
        parent_prefix = root
        parent_title = root_title
    elif len(parts) >= 2:
        title = _folder_title(parts[-1], domain)
        subtitle = root_title
        scope_label = "Title" if domain == "movie" and len(parts) == 2 else "Folder"
        kind = "movie_title" if domain == "movie" and len(parts) == 2 else "media_folder"
        parent_prefix = "/".join(parts[:-1])
        parent_title = parts[-2].title() if len(parts) == 2 else _folder_title(parts[-2], domain)

    return MediaScope(
        prefix=normalized,
        root=root,
        domain=domain,
        kind=kind,
        match=match,
        title=title,
        subtitle=subtitle,
        scope_label=scope_label,
        parent_prefix=parent_prefix,
        parent_title=parent_title,
    )


def resolve_media_scope(
        connection: DBClient,
        prefix: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> MediaScope:
    return resolve_media_scopes(connection, [prefix], library_types=library_types)[0]


def resolve_media_scopes(
        connection: DBClient,
        prefixes: list[str],
        *,
        library_types: Mapping[str, str] | None = None,
        omit_ambiguous: bool = False,
) -> list[MediaScope]:
    normalized_prefixes = [normalize_scope_prefix(prefix) for prefix in prefixes]
    if not normalized_prefixes:
        return []
    unique_prefixes = list(dict.fromkeys(normalized_prefixes))
    nonempty_prefixes = [prefix for prefix in unique_prefixes if prefix]
    exact_presence: dict[str, list[bool]] = {prefix: [] for prefix in nonempty_prefixes}
    for prefix_batch in _chunks(nonempty_prefixes, 200):
        exact_rows = connection.execute(
            select(library_items.c.rel_path, LIBRARY_ITEM_PRESENT.label("present"))
            .where(library_items.c.rel_path.in_(prefix_batch))
        ).fetchall()
        for rel_path, present in exact_rows:
            exact_presence[str(rel_path)].append(bool(present))
    active_descendant_prefixes: set[str] = set()
    exact_prefixes = [prefix for prefix, presence in exact_presence.items() if presence]
    for prefix_batch in _chunks(exact_prefixes, 200):
        prefix_queries = [select(literal(prefix).label("prefix")) for prefix in prefix_batch]
        prefix_table = union_all(*prefix_queries).cte("scope_prefixes")
        active_descendant_prefixes.update(
            str(prefix)
            for prefix in connection.execute(
                select(prefix_table.c.prefix).where(
                    exists(
                        select(library_items.c.id).where(
                            LIBRARY_ITEM_PRESENT,
                            scope_descendant_filter(library_items.c.rel_path, prefix_table.c.prefix),
                        )
                    )
                )
            ).scalars().all()
        )
    scopes_by_prefix: dict[str, MediaScope] = {}
    for prefix in unique_prefixes:
        exact_rows = exact_presence.get(prefix, [])
        active_exact_count = sum(exact_rows)
        active_descendant_match = prefix in active_descendant_prefixes
        if omit_ambiguous and (active_exact_count > 1 or (active_exact_count and active_descendant_match)):
            continue
        if active_exact_count > 1:
            raise MediaScopeConflict(
                f"Media scope {prefix!r} is ambiguous because multiple active items share that path."
            )
        if active_exact_count and active_descendant_match:
            raise MediaScopeConflict(
                f"Media scope {prefix!r} is ambiguous because it is both an item and a folder prefix."
            )
        exact_match = bool(active_exact_count or (exact_rows and not active_descendant_match))
        scopes_by_prefix[prefix] = media_scope_from_prefix(
            prefix,
            match="exact_item" if exact_match else "descendants",
            library_types=library_types,
        )
    return [scopes_by_prefix[prefix] for prefix in normalized_prefixes if prefix in scopes_by_prefix]


def scope_rel_path_filter(column: Any, scope: MediaScope | str) -> Any:
    legacy_prefix = isinstance(scope, str)
    resolved = _legacy_scope(scope)
    if not resolved.prefix:
        return true()
    if resolved.match == "exact_item":
        return column == resolved.prefix
    descendant_filter = scope_descendant_filter(column, resolved.prefix)
    if legacy_prefix:
        return or_(column == resolved.prefix, descendant_filter)
    return descendant_filter


def scope_descendant_filter(column: Any, prefix: Any) -> Any:
    if isinstance(prefix, str):
        normalized = normalize_scope_prefix(prefix)
        if not normalized:
            return true()
        lower_bound = f"{normalized}/"
        upper_bound = f"{normalized}0"
    else:
        lower_bound = prefix + "/"
        upper_bound = prefix + "0"
    binary_column = column.collate("BINARY")
    return and_(binary_column >= lower_bound, binary_column < upper_bound)


def scope_ancestor_prefixes(prefix: str) -> list[str]:
    normalized = normalize_scope_prefix(prefix)
    parts = PurePosixPath(normalized).parts
    return ["/".join(parts[:index]) for index in range(1, len(parts))]


def scope_prefix_overlap_filter(column: Any, scope: MediaScope) -> Any:
    if not scope.prefix:
        return true()
    filters = [column == scope.prefix]
    ancestors = scope_ancestor_prefixes(scope.prefix)
    if ancestors:
        filters.append(column.in_(ancestors))
    if scope.match == "descendants":
        filters.append(scope_descendant_filter(column, scope.prefix))
    return or_(*filters)


def path_matches_scope(rel_path: str, scope: MediaScope | str) -> bool:
    normalized_path = normalize_scope_prefix(rel_path)
    legacy_prefix = isinstance(scope, str)
    resolved = _legacy_scope(scope)
    if not resolved.prefix:
        return True
    if resolved.match == "exact_item":
        return normalized_path == resolved.prefix
    return (
        (legacy_prefix and normalized_path == resolved.prefix)
        or normalized_path.startswith(f"{resolved.prefix}/")
    )


def scopes_overlap(left: MediaScope | str, right: MediaScope | str) -> bool:
    left_scope = _legacy_scope(left)
    right_scope = _legacy_scope(right)
    if not left_scope.prefix or not right_scope.prefix:
        return True
    if left_scope.prefix == right_scope.prefix:
        return True
    if left_scope.match == "exact_item":
        return (
            right_scope.match == "descendants"
            and left_scope.prefix.startswith(f"{right_scope.prefix}/")
        )
    if right_scope.match == "exact_item":
        return right_scope.prefix.startswith(f"{left_scope.prefix}/")
    return (
        left_scope.prefix.startswith(f"{right_scope.prefix}/")
        or right_scope.prefix.startswith(f"{left_scope.prefix}/")
    )


def is_tv_season_prefix(prefix: str, *, library_types: Mapping[str, str] | None = None) -> bool:
    parts = PurePosixPath(normalize_scope_prefix(prefix)).parts
    return len(parts) == 3 and _scope_domain(parts[0], library_types) == "tv"


def is_tv_series_prefix(prefix: str, *, library_types: Mapping[str, str] | None = None) -> bool:
    parts = PurePosixPath(normalize_scope_prefix(prefix)).parts
    return len(parts) == 2 and _scope_domain(parts[0], library_types) == "tv"


def series_context_for_prefix(
        prefix: str,
        *,
        library_types: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    normalized = normalize_scope_prefix(prefix)
    if not is_tv_season_prefix(normalized, library_types=library_types):
        return None
    parts = PurePosixPath(normalized).parts
    return {"prefix": "/".join(parts[:2]), "title": parts[1]}


def _legacy_scope(scope: MediaScope | str) -> MediaScope:
    if isinstance(scope, MediaScope):
        return scope
    return media_scope_from_prefix(scope, match="descendants")


def _scope_domain(root: str, library_types: Mapping[str, str] | None = None) -> ScopeDomain:
    configured = str((library_types or {}).get(root) or "").strip().lower()
    if configured == "tv":
        return "tv"
    if configured == "movie":
        return "movie"
    normalized = root.lower()
    if normalized == "tv":
        return "tv"
    if normalized == "movies":
        return "movie"
    return "other"


def _root_title(root: str) -> str:
    return "TV" if root.lower() == "tv" else root.title()


def _chunks(values: list[str], size: int) -> list[list[str]]:
    return [values[index:index + size] for index in range(0, len(values), size)]
