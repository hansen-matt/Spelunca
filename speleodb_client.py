"""Minimal SpeleoDB REST client (stdlib only).

Environment:
    SPELEODB_TOKEN  API token (sent as "Authorization: Token <key>")
    SPELEODB_URL    instance, default https://www.speleodb.org

Endpoints used (SpeleoDB API v2):
    GET /api/v2/projects/                              -> list of projects
    GET /api/v2/projects/<id>/download/<fmt>/[<sha>/]  -> raw survey bytes
        fmt: ariane_tml / ariane_tmlu (the project's ariane.tml or ariane.tmlu),
             compass_zip (.mak + .dat files),
             dump (zip of the whole commit tree; fallback)
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DEFAULT_URL = "https://www.speleodb.org"
DEFAULT_CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "spelunca" / "speleodb"
SURVEY_SUFFIXES = (".mak", ".tml", ".tmlu")


class SpeleoDBError(Exception):
    pass


@dataclass
class HTTPResponse:
    status: int
    headers: dict[str, str]
    body: bytes


Transport = Callable[[str, str, dict[str, str]], HTTPResponse]


def urllib_transport(method: str, url: str, headers: dict[str, str]) -> HTTPResponse:
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return HTTPResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
    except urllib.error.HTTPError as e:
        return HTTPResponse(e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read() or b"")
    except urllib.error.URLError as e:
        raise SpeleoDBError(f"cannot reach {url}: {e.reason}") from e


def _is_uuid(s: str) -> bool:
    try:
        uuid.UUID(s)
        return True
    except ValueError:
        return False


def _error_text(resp: HTTPResponse) -> str:
    try:
        data = json.loads(resp.body)
        if isinstance(data, dict):
            return str(data.get("error") or data.get("detail") or data)
    except ValueError:
        pass
    return resp.body[:200].decode("utf-8", "replace")


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    root = dest.resolve()
    for member in zf.infolist():
        target = (dest / member.filename).resolve()
        if target != root and root not in target.parents:
            raise SpeleoDBError(f"refusing to extract {member.filename!r} outside the cache")
    zf.extractall(dest)


def find_survey_file(directory: Path, prefer: str | None = None) -> Path | None:
    """The .mak (Compass) or .tml (Ariane) in a directory tree, preferring the top level.

    prefer: "compass" or "ariane" picks that format first when both are present.
    """
    order = list(SURVEY_SUFFIXES)
    if prefer == "ariane":
        order = [".tml", ".tmlu", ".mak"]
    files = sorted((p for p in Path(directory).rglob("*") if p.is_file()),
                   key=lambda p: (len(p.parts), str(p).lower()))
    for suffix in order:
        for p in files:
            if p.suffix.lower() == suffix:
                return p
    return None


class SpeleoDBClient:
    def __init__(self, base_url: str | None = None, token: str | None = None,
                 transport: Transport | None = None):
        self.base_url = (base_url or os.environ.get("SPELEODB_URL") or DEFAULT_URL).rstrip("/")
        self.token = token if token is not None else os.environ.get("SPELEODB_TOKEN")
        self.transport = transport or urllib_transport

    def _get(self, path: str) -> HTTPResponse:
        if not self.token:
            raise SpeleoDBError("SPELEODB_TOKEN is not set")
        headers = {"Authorization": f"Token {self.token}", "Accept": "application/json, */*",
                   "User-Agent": "spelunca"}
        resp = self.transport("GET", f"{self.base_url}{path}", headers)
        if resp.status in (401, 403):
            raise SpeleoDBError(f"SpeleoDB refused the request (HTTP {resp.status}): "
                                f"{_error_text(resp)}; check SPELEODB_TOKEN")
        return resp

    def list_projects(self) -> list[dict]:
        resp = self._get("/api/v2/projects/")
        if resp.status != 200:
            raise SpeleoDBError(f"project list failed (HTTP {resp.status}): {_error_text(resp)}")
        data = json.loads(resp.body)
        if isinstance(data, dict):  # tolerate an envelope
            data = data.get("data", data.get("results", data))
        if not isinstance(data, list):
            raise SpeleoDBError("unexpected project list format")
        return data

    def resolve_project(self, name_or_id: str, projects: list[dict] | None = None) -> dict:
        projects = projects if projects is not None else self.list_projects()
        key = name_or_id.strip()
        if _is_uuid(key):
            for p in projects:
                if str(p.get("id", "")).lower() == key.lower():
                    return p
            raise SpeleoDBError(f"no project with id {key} is visible to this token")
        exact = [p for p in projects if str(p.get("name", "")).lower() == key.lower()]
        if len(exact) == 1:
            return exact[0]
        partial = exact or [p for p in projects if key.lower() in str(p.get("name", "")).lower()]
        if len(partial) == 1:
            return partial[0]
        if not partial:
            raise SpeleoDBError(f"no project named {key!r}; use --list-projects")
        names = ", ".join(f"{p.get('name')} ({p.get('id')})" for p in partial)
        raise SpeleoDBError(f"{key!r} matches several projects: {names}; use the UUID")

    def download(self, project_id: str, fmt: str, commit: str | None = None) -> HTTPResponse:
        path = f"/api/v2/projects/{project_id}/download/{fmt}/"
        if commit:
            if not re.fullmatch(r"[0-9a-fA-F]{4,40}", commit):
                raise SpeleoDBError(f"bad commit sha {commit!r}")
            path += f"{commit}/"
        return self._get(path)

    def fetch_survey(self, name_or_id: str, commit: str | None = None,
                     cache_dir: str | Path | None = None) -> Path:
        """Download a project's raw survey files and return the .mak or .tml path."""
        project = self.resolve_project(name_or_id)
        pid = str(project.get("id", ""))
        ptype = str(project.get("type", "")).lower()
        latest = (project.get("latest_commit") or {}).get("id")
        sha = commit or latest
        # both name the cache directory: never let the server's answer pick a path
        if not _is_uuid(pid):
            raise SpeleoDBError(f"project id {pid!r} is not a UUID")
        if sha is not None and not re.fullmatch(r"[0-9a-fA-F]{4,40}", str(sha)):
            raise SpeleoDBError(f"bad commit sha {sha!r}")
        root = Path(cache_dir) if cache_dir else DEFAULT_CACHE
        dest = root / pid / (sha or "latest")
        if sha and (dest / ".complete").exists():
            found = find_survey_file(dest, ptype)
            if found:
                return found

        if ptype == "ariane":  # a project holds ariane.tml or ariane.tmlu
            formats = ["ariane_tml", "ariane_tmlu", "dump"]
        elif ptype == "compass":
            formats = ["compass_zip", "dump"]
        else:
            raise SpeleoDBError(f"project {project.get('name')!r} is type {ptype!r}; "
                                "only Compass and Ariane projects are supported")
        errors = []
        for fmt in formats:
            resp = self.download(pid, fmt, commit)
            if resp.status != 200:
                errors.append(f"{fmt}: HTTP {resp.status} {_error_text(resp)}")
                if resp.status in (404, 422):
                    continue
                break
            dest.mkdir(parents=True, exist_ok=True)
            if fmt in ("ariane_tml", "ariane_tmlu"):
                (dest / f"ariane.{fmt.split('_')[1]}").write_bytes(resp.body)
            else:
                try:
                    with zipfile.ZipFile(io.BytesIO(resp.body)) as zf:
                        _safe_extract(zf, dest)
                except zipfile.BadZipFile as e:
                    raise SpeleoDBError(f"{fmt} download is not a zip: {e}") from e
            found = find_survey_file(dest, ptype)
            if found is None:
                errors.append(f"{fmt}: no .mak or .tml in the download")
                continue
            (dest / ".complete").write_text(json.dumps(
                {"project": pid, "name": project.get("name"), "commit": sha, "format": fmt}))
            print(f"SpeleoDB: {project.get('name')} ({ptype}) commit {sha or 'latest'} -> {found}",
                  file=sys.stderr)
            return found
        raise SpeleoDBError(f"could not download {project.get('name')!r}: " + "; ".join(errors))


def format_project_table(projects: list[dict]) -> str:
    rows = []
    for p in sorted(projects, key=lambda p: str(p.get("name", "")).lower()):
        commit = (p.get("latest_commit") or {}).get("id") or "-"
        rows.append(f"{p.get('id')}  {str(p.get('type', '')):9}  {commit[:10]:10}  {p.get('name')}")
    return "\n".join(rows)


if __name__ == "__main__":
    print(format_project_table(SpeleoDBClient().list_projects()))
