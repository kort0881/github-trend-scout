from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .models import RepoRaw, ScoredRepo

logger = logging.getLogger("scout.verify")

# HTTP-статусы, при которых репозитория больше нет (удалён, DMCA, заблокирован)
DEAD_STATUSES = {404, 410, 451}


def _license_str(details: dict) -> str | None:
    lic = details.get("license") or {}
    if not isinstance(lic, dict):
        return None
    return lic.get("spdx_id") or lic.get("name") or None


def apply_details(raw: RepoRaw, details: dict) -> RepoRaw:
    """Обновляет метрики и флаги репозитория по свежему ответу GitHub API."""
    data = raw.model_dump()
    data.update(
        {
            "stars": int(details.get("stargazers_count", raw.stars) or 0),
            "forks": int(details.get("forks_count", raw.forks) or 0),
            "description": details.get("description", raw.description),
            "language": details.get("language", raw.language),
            "license": _license_str(details) or raw.license,
            "pushed_at": details.get("pushed_at") or raw.pushed_at,
            "archived": bool(details.get("archived")),
            "disabled": bool(details.get("disabled")),
            "fork": bool(details.get("fork")),
        }
    )
    return RepoRaw.model_validate(data)


def _probe(client, full_name: str) -> tuple[int | None, dict | None]:
    probe = getattr(client, "repo_probe", None)
    if callable(probe):
        res = probe(full_name)
        if isinstance(res, tuple) and len(res) == 2:
            status = res[0]
            status = int(status) if isinstance(status, int) else None
            details = res[1] if isinstance(res[1], dict) else None
            return status, details
        return None, None
    # совместимость с простыми клиентами/моками: есть только repo_details
    details = client.repo_details(full_name)
    return (200, details) if isinstance(details, dict) else (None, None)


def probe_repo(raw: RepoRaw, client) -> tuple[bool, str, RepoRaw]:
    """Проверяет один репозиторий. Возвращает (жив, причина_отсева, обновлённая запись)."""
    status, details = _probe(client, raw.full_name)
    if status in DEAD_STATUSES:
        return False, f"HTTP {status}", raw
    if details:
        fresh = apply_details(raw, details)
        if fresh.archived:
            return False, "архивный", fresh
        if fresh.disabled:
            return False, "отключён", fresh
        if fresh.fork:
            return False, "форк", fresh
        return True, "", fresh
    # сеть/лимит: не выбрасываем кандидата по неопределённой ошибке
    return True, "не проверен (сеть/лимит)", raw


def verify_repos(repos: list[RepoRaw], client) -> tuple[list[RepoRaw], list[tuple[str, str]]]:
    alive: list[RepoRaw] = []
    dropped: list[tuple[str, str]] = []
    for raw in repos:
        ok, reason, fresh = probe_repo(raw, client)
        if ok:
            alive.append(fresh)
        else:
            dropped.append((raw.full_name, reason))
            logger.warning("Verify: %s выброшен — %s", raw.full_name, reason)
    if dropped:
        logger.info("Verify: проверено %s, отсеяно %s (удалённые/архивные/отключённые)", len(repos), len(dropped))
    else:
        logger.info("Verify: проверено %s, все живые", len(repos))
    return alive, dropped


def verify_scored(items: list[ScoredRepo], client) -> tuple[list[ScoredRepo], list[tuple[str, str]]]:
    alive, dropped = verify_repos([item.raw for item in items], client)
    fresh_by_name = {raw.full_name: raw for raw in alive}
    kept = [item.model_copy(update={"raw": fresh_by_name[item.raw.full_name]}) for item in items if item.raw.full_name in fresh_by_name]
    return kept, dropped


# --------------------------- аудит опубликованных выпусков ---------------------------

REPORT_NAME = "repo_status.json"
RELEASE_DIR_RE = r"^\d{4}-\d{2}-\d{2}(-\d+)?$"


def _release_dirs(output_dir: Path) -> list[Path]:
    import re

    dirs = [
        p for p in output_dir.iterdir()
        if p.is_dir() and re.fullmatch(RELEASE_DIR_RE, p.name) and (p / "repos.json").exists()
    ]
    return sorted(dirs, key=lambda p: p.name)


def check_release(release_dir: Path, client) -> list[dict]:
    repos = json.loads((release_dir / "repos.json").read_text(encoding="utf-8"))
    result: list[dict] = []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for item in repos:
        name = item.get("full_name", "")
        raw = RepoRaw.model_validate(item)
        ok, reason, _ = probe_repo(raw, client)
        result.append(
            {
                "full_name": name,
                "alive": ok,
                "reason": reason,
                "archived": bool(item.get("archived")) or reason == "архивный",
                "checked_at": now,
            }
        )
    return result


def main(argv: list[str] | None = None) -> int:
    from .ingestion import GitHubClient

    parser = argparse.ArgumentParser(description="Проверка актуальности опубликованных репозиториев")
    parser.add_argument("--release", help="каталог выпуска (например output/2026-12-05); по умолчанию последний")
    parser.add_argument("--output-dir", default=os.getenv("OUTPUT_DIR") or str(Path(__file__).resolve().parent.parent / "output"))
    parser.add_argument("--report", help="куда записать JSON-отчёт (по умолчанию <output-dir>/repo_status.json)")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if not args.quiet else logging.WARNING,
                        format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    output_dir = Path(args.output_dir)
    if args.release:
        release = Path(args.release)
        if not release.is_absolute():
            release = (Path.cwd() / release) if release.exists() else (output_dir / release.name)
    else:
        dirs = _release_dirs(output_dir)
        if not dirs:
            print("Выпусков с repos.json не найдено")
            return 0
        release = dirs[-1]

    client = GitHubClient((os.getenv("GITHUB_TOKEN") or "").strip() or None)
    statuses = check_release(release, client)
    report = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "release": release.name,
        "alive": sum(1 for s in statuses if s["alive"]),
        "dead": [s["full_name"] for s in statuses if not s["alive"]],
        "repos": statuses,
    }
    report_path = Path(args.report) if args.report else output_dir / REPORT_NAME
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Проверка {release.name}: живых {report['alive']} из {len(statuses)}; битые: {', '.join(report['dead']) or 'нет'}")
    print(f"Отчёт: {report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
