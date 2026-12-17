"""STRM 文件发现与 NFO 通知内容解析"""

import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from xml.etree import ElementTree


def scan(root: Path) -> Dict[str, float]:
    """完整扫描目录，失败时抛错以保留上次记录，不跟随目录符号链接"""
    if not root.is_dir():
        raise OSError("监控目录不可用")
    result = {}

    def fail(error):
        raise error

    for directory, _, files in os.walk(root, followlinks=False, onerror=fail):
        for name in sorted(files, key=str.casefold):
            path = Path(directory) / name
            if path.suffix.lower() == ".strm" and not path.is_symlink():
                try:
                    result[str(path)] = path.stat().st_mtime
                except OSError:
                    # 文件可能在扫描过程中被整理器移动，跳过本次观察即可。
                    continue
    return dict(sorted(result.items()))


def metadata(path: Path, now: float) -> Optional[dict]:
    """优先匹配同名 NFO，单文件电影目录才允许使用 movie.nfo"""
    nfo = path.with_suffix(".nfo")
    if not nfo.is_file():
        siblings = [p for p in path.parent.iterdir() if p.suffix.lower() == ".strm"]
        if len(siblings) != 1:
            return None
        nfo = path.parent / "movie.nfo"
    if not nfo.is_file():
        return None
    try:
        stat = nfo.stat()
        raw = nfo.read_bytes()
    except OSError:
        return None
    if now - stat.st_mtime < 2 or stat.st_size > 2 * 1024 * 1024:
        return None
    try:
        raw = raw.decode("utf-8-sig").encode("utf-8")
    except UnicodeDecodeError:
        return None
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        return None
    try:
        tree = ElementTree.fromstring(raw)
    except ElementTree.ParseError:
        return None
    if tree.tag not in {"movie", "episodedetails", "musicvideo"}:
        return None

    def value(tag):
        return (tree.findtext(tag) or "").strip()

    def values(tag, child=None, limit=20):
        nodes = tree.findall(tag)
        if child:
            nodes = [node.find(child) for node in nodes]
        return [node.text.strip() for node in nodes if node is not None and node.text and node.text.strip()][:limit]

    title = value("title")
    if not title:
        return None
    image = value("cover") or value("thumb") or value("fanart/thumb")
    if urlparse(image).scheme not in {"http", "https"}:
        image = None
    ids = {}
    for node in tree.findall("uniqueid"):
        if node.text and node.text.strip():
            ids[str(node.get("type") or "").casefold()] = node.text.strip()
    kind = {"movie": "电影", "episodedetails": "剧集", "musicvideo": "音乐视频"}[tree.tag]
    season = value("season")
    episode = value("episode")
    episode_code = f"S{int(season):02d}E{int(episode):02d}" if season.isdigit() and episode.isdigit() else ""
    return {
        "title": title,
        "original_title": value("originaltitle"),
        "media_type": kind,
        "year": value("year"),
        "premiered": value("premiered"),
        "plot": value("plot"),
        "tagline": value("tagline"),
        "rating": value("rating"),
        "mpaa": value("mpaa"),
        "actors": values("actor/name", limit=10),
        "directors": values("director", limit=10),
        "tags": [n.text.strip() for n in tree.findall("tag") if n.text][:6],
        "genres": values("genre", limit=10),
        "studio": value("studio"),
        "season": season,
        "episode": episode,
        "episode_code": episode_code,
        "show_title": value("showtitle"),
        "tmdb_id": ids.get("tmdb", ""),
        "imdb_id": ids.get("imdb", ""),
        "image": image,
        "file": path.name,
    }


def reconcile(
    previous: Optional[dict],
    files: Dict[str, float],
    now: float,
    *,
    initial_window: int = 0,
) -> dict:
    """记录文件修改时间，发现新增 STRM，并跳过已经通知过的路径。"""
    normalized_files = {}
    for path, modified in files.items():
        try:
            normalized_files[str(path)] = float(modified)
        except (TypeError, ValueError):
            continue

    if previous is None:
        pending = {}
        if initial_window > 0:
            for path, modified in normalized_files.items():
                if 0 <= now - modified <= initial_window:
                    pending[path] = min(modified, now)
        return {
            "known": sorted(normalized_files),
            "files": dict(sorted(normalized_files.items())),
            "pending": dict(sorted(pending.items())),
            "sent": [],
        }
    known = {str(path) for path in previous.get("known", []) if str(path).strip()}
    previous_pending = previous.get("pending", {})
    pending = {
        str(path): started
        for path, started in previous_pending.items()
        if str(path) in normalized_files
    } if isinstance(previous_pending, dict) else {}
    previous_files = {}
    raw_files = previous.get("files", {})
    if isinstance(raw_files, dict):
        for path, modified in raw_files.items():
            try:
                previous_files[str(path)] = float(modified)
            except (TypeError, ValueError):
                continue

    raw_sent = previous.get("sent")
    if isinstance(raw_sent, dict):
        sent = {str(path) for path in raw_sent if str(path).strip()}
    elif isinstance(raw_sent, (list, tuple, set)):
        sent = {str(path) for path in raw_sent if str(path).strip()}
    elif "sent" not in previous:
        # 旧版没有发送账本。已记录且不在待处理队列中的路径已经走过旧版
        # 生命周期，迁移时视为已通知，避免全量重建再次刷屏。
        sent = known - set(pending)
    else:
        sent = set()

    for path in sorted(normalized_files.keys() - known):
        if path not in sent:
            pending.setdefault(path, now)

    # 同一路径被重新生成/覆盖时也重新排队；旧版状态没有 files 映射时只建立基线。
    for path in sorted(normalized_files.keys() & known):
        old_modified = previous_files.get(path)
        if old_modified is not None and normalized_files[path] > old_modified + 1 and path not in sent:
            pending.setdefault(path, now)
    return {
        "known": sorted(normalized_files),
        "files": dict(sorted(normalized_files.items())),
        "pending": {path: pending[path] for path in sorted(pending)},
        "sent": sorted(sent),
    }

def pending_candidates(state: Dict[str, dict]) -> List[Tuple[float, str, str]]:
    """按进入待处理队列的时间返回所有目录候选，保证多目录轮询公平。"""
    candidates: List[Tuple[float, str, str]] = []
    for root, record in state.items():
        if not isinstance(record, dict) or not isinstance(record.get("pending"), dict):
            continue
        for path, started in record["pending"].items():
            try:
                timestamp = float(started)
            except (TypeError, ValueError):
                continue
            candidates.append((timestamp, str(root), str(path)))
    return sorted(candidates, key=lambda item: (item[0], item[1], item[2]))
