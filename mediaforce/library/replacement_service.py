import json
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

REQUEST_TIMEOUT_SECONDS = 15


class ReplacementRefused(ValueError):
    pass


class FileService:
    def __init__(self, service: str, address: str, key: str) -> None:
        self.service = service
        self.address = address
        self._key = key
        self.file_resource = "episodefile" if service == "sonarr" else "moviefile"

    def request(self, method: str, resource: str, body: dict[str, Any] | None = None, *, allow_missing: bool = False) -> Any:
        url = urlsplit(self.address)
        host = url.hostname
        if url.scheme not in {"http", "https"} or not host or url.username or url.password or url.query or url.fragment:
            raise ReplacementRefused(f"Check the {self.service.title()} server address in Settings.")
        connection_type = HTTPSConnection if url.scheme == "https" else HTTPConnection
        connection = connection_type(host, url.port, timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            connection.request(method, f"{url.path.rstrip('/')}/api/v3/{resource}", json.dumps(body) if body else None,
                               {"X-Api-Key": self._key, "Content-Type": "application/json"})
            response = connection.getresponse()
            if allow_missing and response.status == 404:
                return None
            if not 200 <= response.status < 300:
                raise ReplacementRefused(f"{self.service.title()} declined the request. Check its address and key, then try again.")
            if method == "DELETE":
                return True
            return json.loads(response.read())
        except (OSError, HTTPException, UnicodeError, json.JSONDecodeError):
            raise ReplacementRefused(f"Couldn’t get an answer from {self.service.title()}. Try again.") from None
        finally:
            connection.close()

    def find_file(self, relative: PurePosixPath, size: int) -> dict[str, Any]:
        roots = [PurePosixPath(root["path"]) for root in self.request("GET", "rootfolder") if root.get("path")]
        expected = {root / relative for root in roots}
        tv = self.service == "sonarr"
        matches = []
        for title in self.request("GET", "series" if tv else "movie"):
            folder = PurePosixPath(title["path"])
            if not any(path.is_relative_to(folder) for path in expected):
                continue
            parameter = "seriesId" if tv else "movieId"
            for file in self.request("GET", f"{self.file_resource}?{parameter}={int(title['id'])}"):
                path = PurePosixPath(file["path"])
                if path in expected and path.is_relative_to(folder) and file["size"] == size:
                    matches.append((file, title["id"]))
        if len(matches) != 1:
            raise ReplacementRefused(f"{self.service.title()} couldn’t identify this exact file in its library.")
        file, title_id = matches[0]
        file_id = int(file["id"])
        if tv:
            episodes = self.request("GET", f"episode?episodeFileId={file_id}")
            ids = [episode["id"] for episode in episodes if episode["episodeFileId"] == file_id and episode["seriesId"] == title_id]
            if not ids or len(ids) != len(episodes):
                raise ReplacementRefused("Sonarr couldn’t identify the episodes in this file.")
            command = {"name": "EpisodeSearch", "episodeIds": sorted(ids)}
        else:
            command = {"name": "MoviesSearch", "movieIds": [title_id]}
        return {"address": self.address, "service": self.service, "file_id": file_id,
                "path": file["path"], "size": size, "command": command}
