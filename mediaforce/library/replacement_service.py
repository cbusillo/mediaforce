import json
import time
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import PurePath, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

REQUEST_TIMEOUT_SECONDS = 15
MOVIE_SCAN_WAIT_SECONDS = 120


# https://github.com/Radarr/Radarr/blob/develop/src/NzbDrone.Core/MediaFiles/DiskScanService.cs
def radarr_ignores_video(relative: PurePath) -> bool:
    folders = {"extras", "extrafanart", "behind the scenes", "deleted scenes", "featurettes", "interviews", "other",
               "scenes", "sample", "samples", "shorts", "trailers"}
    suffixes = ("-trailer", "-other", "-behindthescenes", "-deleted", "-featurette", "-interview", "-scene", "-short")
    return any(part.casefold() in folders for part in relative.parts[:-1]) or relative.stem.casefold().endswith(suffixes)


class ReplacementRefused(ValueError):
    pass


class ServiceBusy(ReplacementRefused):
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
            if response.status in {429, 503}:
                raise ServiceBusy(f"{self.service.title()} is busy. Try again in a moment.")
            if not 200 <= response.status < 300:
                raise ReplacementRefused(f"{self.service.title()} declined the request. Check its address and key, then try again.")
            if method == "DELETE":
                return True
            return json.loads(response.read())
        except (OSError, HTTPException, UnicodeError, json.JSONDecodeError):
            raise ReplacementRefused(f"Couldn’t get an answer from {self.service.title()}. Try again.") from None
        finally:
            connection.close()

    def movie_folder(self, relative: PurePosixPath) -> dict[str, Any]:
        roots = self.request("GET", "rootfolder")
        expected = {PurePosixPath(root["path"]) / relative.parts[0] for root in roots}
        matches = [movie for movie in self.request("GET", "movie") if PurePosixPath(movie["path"]) in expected]
        if len(matches) != 1:
            raise ReplacementRefused("Radarr couldn’t identify this movie folder.")
        return matches[0]

    def find_file(self, relative: PurePosixPath, size: int, *, movie_folder_only: bool = False) -> dict[str, Any]:
        if movie_folder_only:
            movie = self.movie_folder(relative)
            titles = [movie]
            expected = {PurePosixPath(movie["path"], *relative.parts[1:])}
        else:
            roots = [PurePosixPath(root["path"]) for root in self.request("GET", "rootfolder") if root.get("path")]
            expected = {root / relative for root in roots}
            titles = self.request("GET", "series" if self.service == "sonarr" else "movie")
        tv = self.service == "sonarr"
        matches = []
        for title in titles:
            folder = PurePosixPath(title["path"])
            if not any(path.is_relative_to(folder) for path in expected):
                continue
            parameter = "seriesId" if tv else "movieId"
            for file in self.request("GET", f"{self.file_resource}?{parameter}={int(title['id'])}"):
                path = PurePosixPath(file["path"])
                if path in expected and path.is_relative_to(folder) and file["size"] == size:
                    matches.append((file, title["id"]))
        if len(matches) != 1:
            if movie_folder_only:
                raise ReplacementRefused("Radarr doesn’t list this exact extra as its movie file. Choose Add beside to keep it and find the movie.")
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

    def movie_files(self, movie_id: int) -> list[dict[str, Any]]:
        files = self.request("GET", f"moviefile?movieId={movie_id}")
        if not isinstance(files, list) or not all(isinstance(file, dict) for file in files):
            raise ReplacementRefused("Radarr couldn’t confirm which file it tracks. The movie search can be retried.")
        return files

    def rescan_movie(self, movie_id: int) -> None:
        command = self.movie_command({"name": "RescanMovie", "movieId": movie_id})
        deadline = time.monotonic() + MOVIE_SCAN_WAIT_SECONDS
        while True:
            try:
                status = self.request("GET", f"command/{int(command['id'])}")["status"]
            except ServiceBusy:
                status = "queued"
            if status == "completed":
                return
            if status not in {"queued", "started"} or time.monotonic() >= deadline:
                raise ReplacementRefused("The extra was kept. Once Radarr finishes scanning, choose Add beside again.")
            time.sleep(0.5)

    def movie_command(self, command: dict[str, Any]) -> dict[str, Any]:
        try:
            return self.search(command)
        except ServiceBusy:
            time.sleep(1)
            return self.search(command)

    def search(self, command: dict[str, Any]) -> dict[str, Any]:
        response = self.request("POST", "command", command)
        if not isinstance(response, dict) or not response.get("id"):
            raise ReplacementRefused(f"{self.service.title()} didn’t confirm the request. Try again.")
        return response
