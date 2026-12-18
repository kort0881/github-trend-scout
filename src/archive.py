from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from .models import ScoredRepo

logger = logging.getLogger(__name__)

ARCHIVE_NAME = "archive.json"
# репозитории, уже показанные в роликах (ведёт видеоконвейер; пайплайн отсеивает их так же, как архив)
VIDEO_USED_NAME = "video_used.json"


class Archive:
    """Постоянный список уже выходивших репозиториев (output/archive.json, коммитится в репо).

    SQLite в data/ живёт локально или в кэше CI, поэтому «не повторяться» гарантирует
    только файл внутри репозитория: он обновляется вместе с выпуском и переезжает
    между прогонами вместе с git.

    Второй источник повторов — `output/video_used.json`: репозитории, которые уже
    попали в ролики (в том числе добраны в ролик из будущего выпуска). Его пополняет
    видеоконвейер, пайплайн только читает и исключает.
    """

    def __init__(self, path: Path, video_used_path: Path | None = None):
        self.path = Path(path)
        self.repos: dict[str, dict] = self._load()
        self.video_path = Path(video_used_path) if video_used_path else self.path.parent / VIDEO_USED_NAME
        self.video_used: dict[str, dict] = self._load_video()

    def _load_video(self) -> dict[str, dict]:
        if not self.video_path.exists():
            return {}
        try:
            data = json.loads(self.video_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Archive: %s не прочитан (%s), считаю пустым", self.video_path, exc)
            return {}
        items = data.get("repos", data) if isinstance(data, dict) else data
        if isinstance(items, list):
            return {str(name): {} for name in items}
        if isinstance(items, dict):
            return {str(k): (v if isinstance(v, dict) else {}) for k, v in items.items()}
        return {}

    def in_video(self, full_name: str) -> bool:
        return full_name in self.video_used

    def _load(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Archive: %s не прочитан (%s), считаю пустым", self.path, exc)
            return {}
        if isinstance(data, dict):
            items = data.get("repos", data)
        elif isinstance(data, list):
            items = {str(name): {} for name in data}
        else:
            items = {}
        return {str(k): (v if isinstance(v, dict) else {}) for k, v in items.items()}

    def __len__(self) -> int:
        return len(self.repos)

    def contains(self, full_name: str) -> bool:
        return full_name in self.repos or full_name in self.video_used

    def exclude(self, repos: list) -> list:
        """Убирает репозитории, которые уже были в прошлых выпусках или в роликах."""
        fresh = [repo for repo in repos if not self.contains(repo.full_name)]
        skipped = len(repos) - len(fresh)
        if skipped:
            logger.info("Archive: %s уже выходивших/показанных репозиториев исключено", skipped)
        return fresh

    def add_release(self, release_date: str, items: list[ScoredRepo]) -> None:
        for item in items:
            name = item.raw.full_name
            entry = self.repos.get(name) or {"releases": [], "times": 0}
            releases = list(entry.get("releases") or [])
            is_new_release = release_date not in releases
            if is_new_release:
                releases.append(release_date)
            entry.update(
                {
                    "releases": releases,
                    "times": int(entry.get("times", 0)) + (1 if is_new_release else 0),
                    "last": release_date,
                    "score": item.final_score,
                    "html_url": item.raw.html_url,
                }
            )
            self.repos[name] = entry

    def save(self) -> None:
        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "count": len(self.repos),
            "repos": dict(sorted(self.repos.items())),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            logger.info("Archive: %s репозиториев в архиве (%s)", len(self.repos), self.path)
        except OSError as exc:
            logger.warning("Archive: не удалось записать %s (%s)", self.path, exc)

    def mark_used_in_video(self, names: list[str], label: str, date_str: str | None = None) -> None:
        """Отмечает репозитории как показанные в ролике (вызывает видеоконвейер после сдачи)."""
        date_str = date_str or datetime.now(timezone.utc).date().isoformat()
        for name in names:
            entry = self.video_used.get(name) or {"videos": []}
            videos = list(entry.get("videos") or [])
            if date_str not in videos:
                videos.append(date_str)
            entry.update({"videos": videos, "last": date_str, "label": label})
            self.video_used[name] = entry
        self.save_video()

    def save_video(self) -> None:
        payload = {
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "count": len(self.video_used),
            "repos": dict(sorted(self.video_used.items())),
        }
        self.video_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.video_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            logger.info("Archive: %s репозиториев в video_used.json (%s)", len(self.video_used), self.video_path)
        except OSError as exc:
            logger.warning("Archive: не удалось записать %s (%s)", self.video_path, exc)
