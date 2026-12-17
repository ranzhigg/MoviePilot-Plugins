"""按目录发现新 STRM 并逐条发送媒体通知。"""

from pathlib import Path
from threading import RLock
from time import time
from typing import Any, Dict, List, Optional, Set, Tuple

from apscheduler.triggers.interval import IntervalTrigger
from jinja2 import ChainableUndefined
from jinja2 import TemplateError
from jinja2.sandbox import SandboxedEnvironment

from app.plugins import _PluginBase
from app.schemas import MessageType, NotificationChannel
from app.sdk.logging import logger

from .engine import metadata, pending_candidates, reconcile, scan


_TEMPLATE_ENV = SandboxedEnvironment(
    autoescape=False,
    undefined=ChainableUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
_DEFAULT_CONFIG = {
    "enabled": False,
    "paths": "",
    "interval": 30,
    "wait": 120,
    "batch": 50,
    "initial_window": 900,
    "recovery_window": 172800,
    "channel": "",
    "title_template": "{{ title }} 已入库",
    "text_template": (
        "{% if media_type %}类型：{{ media_type }}\n{% endif %}"
        "{% if year %}年份：{{ year }}\n{% endif %}"
        "{% if episode_code %}分集：{{ episode_code }}\n{% endif %}"
        "{% if show_title %}剧集：{{ show_title }}\n{% endif %}"
        "{% if original_title %}原名：{{ original_title }}\n{% endif %}"
        "{% if actors %}演员：{{ actors }}\n{% endif %}"
        "{% if directors %}导演：{{ directors }}\n{% endif %}"
        "{% if genres %}类型标签：{{ genres }}\n{% endif %}"
        "{% if tags %}标签：{{ tags }}\n{% endif %}"
        "{% if rating %}评分：{{ rating }}\n{% endif %}"
        "{% if plot %}简介：{{ plot }}\n{% endif %}"
        "{% if file %}文件：{{ file }}{% endif %}"
    ),
    "image": True,
    "year": True,
    "actors": True,
    "tags": True,
    "filename": True,
}
_STATE_META_KEY = "__strmnotify_meta__"
_STATE_VERSION = 3


class StrmNotify(_PluginBase):
    """监控新增 STRM，等待元数据就绪后逐条发送通知。"""

    plugin_name = "STRM逐条通知"
    plugin_desc = "监控新 STRM，等待 NFO/封面后按可编辑模板逐条通知"
    plugin_icon = "https://raw.githubusercontent.com/ranzhigg/MoviePilot-Plugins/main/icons/StrmNotify.svg"
    plugin_version = "3.1.0"
    plugin_author = "ranzhigg"
    author_url = "https://github.com/ranzhigg"
    plugin_config_prefix = "strmnotify_"
    plugin_order = 50
    auth_level = 1

    def __init__(self) -> None:
        """创建实例级锁和运行配置，避免多个插件实例共享队列状态。"""
        super().__init__()
        self._lock = RLock()
        self._enabled = False
        self._config: Dict[str, Any] = dict(_DEFAULT_CONFIG)
        self._roots: List[Path] = []
        self._last_poll_stats: Dict[str, Any] = {}

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """载入配置，新增目录首次扫描时只建立存量基线。"""
        with self._lock:
            self._config = self._normalize_config(config or {})
            self._enabled = bool(self._config["enabled"])
            self._roots = self._normalize_roots(self._config["paths"])
            self._last_poll_stats = {}

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return self._enabled

    @staticmethod
    def _normalize_roots(raw_paths: Any) -> List[Path]:
        """解析绝对监控目录并移除被父目录覆盖的重复路径。"""
        roots = []
        for line in str(raw_paths or "").splitlines():
            value = line.strip()
            if not value:
                continue
            path = Path(value)
            if path.is_absolute():
                roots.append(path.resolve())
        unique = sorted(set(roots))
        return [path for path in unique if not any(parent in path.parents for parent in unique if parent != path)]

    @staticmethod
    def _normalize_config(config: Dict[str, Any]) -> Dict[str, Any]:
        """合并默认值并清理配置类型，兼容旧版保存的缺省字段。"""
        normalized = dict(_DEFAULT_CONFIG)
        normalized.update(config or {})
        normalized["enabled"] = bool(normalized.get("enabled"))
        normalized["paths"] = str(normalized.get("paths") or "")
        normalized["channel"] = str(normalized.get("channel") or "").strip()
        normalized["title_template"] = str(normalized.get("title_template") or "{{ title }} 已入库")[:5000]
        normalized["text_template"] = str(normalized.get("text_template") or _DEFAULT_CONFIG["text_template"])[:5000]
        for key in ("image", "year", "actors", "tags", "filename"):
            normalized[key] = bool(normalized.get(key, True))
        return normalized

    def _number(self, key: str, default: int, low: int, high: int) -> int:
        """读取有界整数配置，异常值回退到安全默认值。"""
        try:
            return max(low, min(high, int(self._config.get(key, default))))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _normalize_state(raw: Any) -> Dict[str, dict]:
        """清理持久化状态，兼容旧版文件快照并迁移已通知路径账本。"""
        if not isinstance(raw, dict):
            return {}
        state: Dict[str, dict] = {}
        meta = raw.get(_STATE_META_KEY)
        if isinstance(meta, dict):
            try:
                version = int(meta.get("version", 0))
            except (TypeError, ValueError):
                version = 0
            state[_STATE_META_KEY] = {
                "version": version,
                "recovered": int(meta.get("recovered", 0) or 0),
            }
        for root, record in raw.items():
            if root == _STATE_META_KEY or not isinstance(record, dict):
                continue
            known = sorted({str(path) for path in record.get("known", []) if str(path).strip()})
            raw_pending = record.get("pending", {})
            pending = {}
            if isinstance(raw_pending, dict):
                for path, started in raw_pending.items():
                    value = str(path).strip()
                    if value:
                        pending[value] = started
            has_files = "files" in record and isinstance(record.get("files"), dict)
            raw_files = record.get("files", {})
            files = {}
            if isinstance(raw_files, dict):
                for path, modified in raw_files.items():
                    value = str(path).strip()
                    if not value:
                        continue
                    try:
                        files[value] = float(modified)
                    except (TypeError, ValueError):
                        continue
            # 保留旧状态没有 files 映射这一事实，让 poll() 能识别并执行一次性补漏。
            # 如果这里无条件补上空 files，升级迁移会误判为已迁移，导致历史漏通知无法恢复。
            entry = {
                "known": known,
                "pending": dict(sorted(pending.items())),
            }
            if has_files:
                entry["files"] = dict(sorted(files.items()))
            raw_sent = record.get("sent")
            if isinstance(raw_sent, dict):
                sent = {str(path) for path in raw_sent if str(path).strip()}
            elif isinstance(raw_sent, (list, tuple, set)):
                sent = {str(path) for path in raw_sent if str(path).strip()}
            elif "sent" not in record:
                # 旧版没有发送账本。已知且不在待处理队列中的路径已经走过
                # 旧版生命周期，迁移为已通知，阻断全量重建重复发送。
                sent = set(known) - set(pending)
            else:
                sent = set()
            entry["sent"] = sorted(sent)
            state[str(root)] = entry
        return state

    def _recent_notified_files(self) -> Optional[Set[str]]:
        """读取近期插件通知中的文件名，用于升级时安全补发旧队列漏项。"""
        message_oper = getattr(getattr(self, "chain", None), "messageoper", None)
        list_by_page = getattr(message_oper, "list_by_page", None)
        if not callable(list_by_page):
            return None
        notified: Set[str] = set()
        try:
            for page in range(1, 11):
                messages = list_by_page(page=page, count=100) or []
                if not messages:
                    break
                for message in messages:
                    mtype = getattr(message, "mtype", None)
                    if isinstance(mtype, MessageType):
                        mtype = mtype.value
                    if mtype not in (MessageType.Plugin.value, "插件"):
                        continue
                    text = str(getattr(message, "text", "") or "")
                    for line in text.splitlines():
                        if line.startswith("文件："):
                            name = line.split("：", 1)[1].strip()
                            if name:
                                notified.add(Path(name).name)
        except Exception as error:
            logger.warning("STRM逐条通知：读取通知历史失败，跳过升级补发（%s）", type(error).__name__)
            return None
        return notified

    def _upgrade_state(
        self,
        state: Dict[str, dict],
        files_by_root: Dict[str, Dict[str, float]],
        legacy_roots: Set[str],
        legacy_known: Dict[str, Set[str]],
        now: float,
    ) -> int:
        """迁移旧状态并只补发近期且未出现在通知历史中的 STRM。"""
        meta = state.get(_STATE_META_KEY) or {}
        try:
            version = int(meta.get("version", 0))
        except (TypeError, ValueError):
            version = 0
        if version >= _STATE_VERSION:
            return 0

        notified = self._recent_notified_files()
        window = self._number("recovery_window", 172800, 0, 604800)
        recovered = 0
        for root_key in legacy_roots:
            record = state.get(root_key)
            files = files_by_root.get(root_key, {})
            if not isinstance(record, dict):
                continue
            # poll() 已先用当前扫描结果补齐了 files；旧 known 必须从快照读取，
            # 否则会把所有候选误看成“刚刚才发现”，从而无法按通知历史做补漏。
            known = set(legacy_known.get(root_key, set()))
            pending = dict(record.get("pending", {})) if isinstance(record.get("pending"), dict) else {}
            sent = {str(path) for path in record.get("sent", []) if str(path).strip()}
            if notified is not None and window > 0:
                for path, modified in files.items():
                    if path in sent or path not in known or now - float(modified) > window:
                        continue
                    if Path(path).name in notified:
                        sent.add(path)
                        pending.pop(path, None)
                        continue
                    if path in pending:
                        continue
                    pending[path] = min(float(modified), now)
                    recovered += 1
            record["known"] = sorted(set(known) | set(files))
            record["files"] = dict(sorted(files.items()))
            record["pending"] = dict(sorted(pending.items()))
            record["sent"] = sorted(sent)
            state[root_key] = record

        state[_STATE_META_KEY] = {
            "version": _STATE_VERSION,
            "recovered": recovered,
        }
        return recovered

    def get_service(self) -> List[Dict[str, Any]]:
        """注册单实例周期扫描任务。"""
        if not self._enabled or not self._roots:
            return []
        return [{
            "id": "StrmNotify_scan",
            "name": "STRM逐条通知扫描",
            "trigger": IntervalTrigger(seconds=self._number("interval", 30, 10, 3600)),
            "func": self.poll,
            "kwargs": {},
        }]

    def _elapsed(self, started: Any, now: float) -> float:
        """计算待处理记录已等待时间，兼容旧状态中的字符串时间戳。"""
        try:
            return max(0.0, now - float(started))
        except (TypeError, ValueError):
            return float(self._number("wait", 120, 10, 86400))

    def _message_channel(self) -> Optional[NotificationChannel]:
        """把配置的渠道值转换成 V3 通知渠道，非法值跟随宿主配置。"""
        selected = str(self._config.get("channel") or "").strip()
        if not selected:
            return None
        try:
            return NotificationChannel(selected)
        except ValueError:
            logger.warning("STRM逐条通知：忽略未知通知渠道")
            return None

    def _format_message(self, info: Dict[str, Any]) -> str:
        """用沙箱化 Jinja 模板渲染正文，兼容 MP 通知模板语法。"""
        context = dict(info)
        context["title"] = str(info.get("title") or "未命名媒体")
        for field, switch in (("year", "year"), ("actors", "actors"), ("tags", "tags"), ("file", "filename")):
            if not self._config.get(switch, True):
                context[field] = ""
        for field in ("actors", "directors", "tags", "genres"):
            value = context.get(field) or []
            context[field] = ", ".join(str(item) for item in value) if isinstance(value, (list, tuple)) else str(value)
        try:
            rendered = _TEMPLATE_ENV.from_string(self._config["text_template"]).render(**context)
        except TemplateError as error:
            logger.warning("STRM逐条通知：正文模板无效，使用兼容正文（%s）", type(error).__name__)
            rendered = "\n".join(
                line for line in (
                    context["title"],
                    f"年份：{context.get('year')}" if context.get("year") else "",
                    f"演员：{context.get('actors')}" if context.get("actors") else "",
                    f"标签：{context.get('tags')}" if context.get("tags") else "",
                    f"文件：{context.get('file')}" if context.get("file") else "",
                ) if line
            )
        return rendered.strip()[:20000]

    def _send_notification(self, info: Dict[str, Any]) -> None:
        """提交一条媒体通知，成功返回后调用方才会确认队列记录。"""
        self.post_message(
            channel=self._message_channel(),
            mtype=MessageType.Plugin,
            title=self._render_title(info),
            text=self._format_message(info),
            image=info.get("image") if self._config.get("image", True) else None,
        )

    def _render_title(self, info: Dict[str, Any]) -> str:
        """渲染通知标题并限制长度，避免模板输出异常内容。"""
        try:
            title = _TEMPLATE_ENV.from_string(self._config["title_template"]).render(**info).strip()
        except TemplateError as error:
            logger.warning("STRM逐条通知：标题模板无效，使用兼容标题（%s）", type(error).__name__)
            title = ""
        return (title or str(info.get("title") or "媒体 已入库"))[:500]

    def poll(self) -> None:
        """扫描所有目录并公平处理待通知队列，失败记录保留到下一轮重试。"""
        if not self._lock.acquire(blocking=False):
            return
        try:
            if not self._enabled:
                return
            state = self._normalize_state(self.get_data("state") or {})
            budget = self._number("batch", 50, 1, 200)
            wait = self._number("wait", 120, 10, 86400)
            initial_window = self._number("initial_window", 900, 0, 86400)
            now = time()
            stats = {
                "at": now,
                "scanned": 0,
                "recovered": 0,
                "sent": 0,
                "waiting": 0,
                "expired": 0,
                "failed": 0,
            }
            dirty = False
            files_by_root: Dict[str, Dict[str, float]] = {}
            legacy_roots: Set[str] = set()
            legacy_known: Dict[str, Set[str]] = {}

            for root in self._roots:
                key = str(root)
                try:
                    files = scan(root)
                except OSError:
                    logger.warning("STRM逐条通知：目录不可用，本轮保留原记录")
                    continue
                previous = state.get(key)
                if isinstance(previous, dict) and "files" not in previous:
                    legacy_roots.add(key)
                    legacy_known[key] = {str(path) for path in previous.get("known", []) if str(path).strip()}
                updated = reconcile(
                    previous,
                    files,
                    now,
                    initial_window=initial_window,
                )
                if updated != previous:
                    state[key] = updated
                    dirty = True
                files_by_root[key] = files
                stats["scanned"] += len(files)

            recovered = self._upgrade_state(state, files_by_root, legacy_roots, legacy_known, now)
            if recovered:
                logger.info("STRM逐条通知：升级补发 %s 条近期漏通知", recovered)
                dirty = True
            elif _STATE_META_KEY not in state and (not self._roots or len(files_by_root) == len(self._roots)):
                state[_STATE_META_KEY] = {"version": _STATE_VERSION, "recovered": 0}
                dirty = True
            stats["recovered"] = recovered

            # 先落盘发现结果和迁移结果，再开始发消息；进程中断时不会丢掉本轮新队列。
            if dirty:
                self.save_data("state", state)
                dirty = False

            for started, root_key, name in pending_candidates(state):
                if budget <= 0:
                    break
                record = state.get(root_key) or {}
                pending = record.get("pending") if isinstance(record, dict) else None
                if not isinstance(pending, dict) or name not in pending:
                    continue
                age = self._elapsed(started, now)
                try:
                    info = metadata(Path(name), now)
                    if info is None:
                        if age >= wait:
                            pending.pop(name, None)
                            dirty = True
                            stats["expired"] += 1
                            logger.info("STRM逐条通知：等待有效 NFO 超时，跳过一条通知")
                        else:
                            stats["waiting"] += 1
                        continue
                    # NFO 可能先落盘、封面稍后才由刮削器补写；窗口内继续轮询，
                    # 到达上限仍无远程封面才发送一条无图通知，避免永久阻塞。
                    if self._config.get("image", True) and not info.get("image"):
                        if age < wait:
                            stats["waiting"] += 1
                            continue
                        logger.info("STRM逐条通知：等待封面超时，发送无封面通知")
                    self._send_notification(info)
                except Exception as error:
                    stats["failed"] += 1
                    logger.warning("STRM逐条通知：处理失败，将重试（%s）", type(error).__name__)
                    continue
                pending.pop(name, None)
                sent = set(record.get("sent", []))
                sent.add(name)
                record["sent"] = sorted(sent)
                budget -= 1
                stats["sent"] += 1
                dirty = True
                # 每条提交后立即落盘，重启最多重发当前这一条，不丢后续队列。
                # 每条成功通知立即落盘；即使全量任务删除并重建 STRM，
                # 已通知路径仍由 sent 账本拦截，不会再次刷屏。
                self.save_data("state", state)
                dirty = False

            if dirty:
                self.save_data("state", state)
            stats["pending"] = sum(
                len((record or {}).get("pending", {}))
                for root, record in state.items()
                if root != _STATE_META_KEY and isinstance(record, dict)
            )
            self._last_poll_stats = stats
        finally:
            self._lock.release()

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """返回逐条通知配置表单与默认值。"""
        fields = [{
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "density": "comfortable", "border": "start", "class": "mb-3"},
            "text": "App 端建议先填写容器内监控目录，再打开插件；保存后可在详情页查看扫描和待通知数量。",
        }]
        for key, label in (("enabled", "启用插件"), ("image", "显示封面"),
                           ("year", "显示年份"), ("actors", "显示演员"),
                           ("tags", "显示标签"), ("filename", "显示文件名")):
            fields.append({
                "component": "VSwitch",
                "props": {"model": key, "label": label, "color": "primary", "inset": True, "hideDetails": True},
            })
        fields.append({
            "component": "VTextarea",
            "props": {
                "model": "title_template",
                "label": "通知标题模板",
                "hint": "支持 Jinja2：{{ title }}、{{ year }}、{{ media_type }}、{{ episode_code }}",
                "persistentHint": True,
                "rows": 2,
                "autoGrow": True,
                "variant": "outlined",
                "density": "comfortable",
                "hideDetails": "auto",
            },
        })
        fields.append({
            "component": "VTextarea",
            "props": {
                "model": "text_template",
                "label": "通知正文模板",
                "hint": "变量：title、original_title、media_type、year、premiered、plot、tagline、rating、mpaa、actors、directors、genres、tags、studio、season、episode、episode_code、show_title、tmdb_id、imdb_id、file。缺失字段为空；模板在受限沙箱中渲染。",
                "persistentHint": True,
                "rows": 8,
                "autoGrow": True,
                "variant": "outlined",
                "density": "comfortable",
                "hideDetails": "auto",
            },
        })
        fields.append({
            "component": "VTextarea",
            "props": {
                "model": "paths",
                "label": "监控目录（MP 容器内绝对路径，每行一个）",
                "hint": "重叠子目录会自动合并；首次扫描只建立存量基线。",
                "persistentHint": True,
                "rows": 3,
                "autoGrow": True,
                "variant": "outlined",
                "density": "comfortable",
                "hideDetails": "auto",
                "placeholder": "/config/media\n/config/strm",
            },
        })
        numeric_fields = []
        for key, label, hint, low, high in ((
            "interval", "扫描间隔（秒）", "10–3600 秒", 10, 3600),
            ("wait", "等待 NFO/封面（秒）", "10–86400 秒", 10, 86400),
            ("batch", "每轮最多通知数", "1–200 条", 1, 200),
            ("initial_window", "首次扫描回溯窗口（秒）", "0–86400 秒；只回溯近期 STRM", 0, 86400),
            ("recovery_window", "升级补漏窗口（秒）", "0–604800 秒；只执行一次", 0, 604800)):
            numeric_fields.append({
                "component": "VCol",
                "props": {"cols": 12, "sm": 4},
                "content": [{
                    "component": "VTextField",
                    "props": {
                        "model": key,
                        "label": label,
                        "type": "number",
                        "min": low,
                        "max": high,
                        "hint": hint,
                        "persistentHint": True,
                        "variant": "outlined",
                        "density": "comfortable",
                        "hideDetails": "auto",
                    },
                }],
            })
        fields.append({"component": "VRow", "props": {"class": "mt-1 mb-1"}, "content": numeric_fields})
        fields.append({
            "component": "VSelect",
            "props": {
                "model": "channel",
                "label": "通知渠道",
                "variant": "outlined",
                "density": "comfortable",
                "hideDetails": "auto",
                "items": [{"title": "跟随 MP 通知配置", "value": ""}]
                + [{"title": item.name, "value": item.value} for item in NotificationChannel],
            },
        })
        fields.append({
            "component": "VAlert",
            "props": {"type": "info", "variant": "tonal", "density": "comfortable", "border": "start", "class": "mt-2"},
            "text": "新增 STRM 会按进入时间公平轮询各监控目录；首次扫描只回溯近期文件，旧版本升级会按通知历史排除已发记录后补发漏项。通知提交后立即持久化，发送异常会自动重试。",
        })
        return [{"component": "VForm", "content": fields}], dict(_DEFAULT_CONFIG)

    @staticmethod
    def _line(text: str, class_name: str = "mb-2") -> Dict[str, Any]:
        """生成可安全换行的详情页文本节点。"""
        return {"component": "div", "props": {"class": class_name, "style": "overflow-wrap: anywhere"}, "text": text}

    def get_page(self) -> List[dict]:
        """展示运行状态、队列统计和监控目录，不额外扫描或发送通知。"""
        with self._lock:
            enabled = self._enabled
            roots = list(self._roots)
            config = dict(self._config)
            state = self._normalize_state(self.get_data("state") or {})
        active = enabled and bool(roots)
        status = "运行中" if active else ("已启用但未配置目录" if enabled else "未启用")
        known = sum(len((state.get(str(root)) or {}).get("known", [])) for root in roots)
        pending = sum(len((state.get(str(root)) or {}).get("pending", {})) for root in roots)
        interval = self._number("interval", 30, 10, 3600)
        wait = self._number("wait", 120, 10, 86400)
        batch = self._number("batch", 50, 1, 200)
        initial_window = self._number("initial_window", 900, 0, 86400)
        recovery_window = self._number("recovery_window", 172800, 0, 604800)
        last_stats = dict(self._last_poll_stats)
        if last_stats:
            last_run = (
                f"最近扫描：发现 {last_stats.get('scanned', 0)} 个，发送 {last_stats.get('sent', 0)} 条，"
                f"等待 {last_stats.get('waiting', 0)} 条，失败 {last_stats.get('failed', 0)} 条，"
                f"队列剩余 {last_stats.get('pending', pending)} 条"
            )
        else:
            last_run = "最近扫描：本次进程启动后尚未执行"
        content = [
            {"component": "VAlert", "props": {"type": "success" if active else "info", "variant": "tonal", "density": "comfortable", "border": "start", "class": "mb-4"},
             "text": f"{status} · 每 {interval} 秒扫描 · 多目录公平轮询"},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "density": "comfortable", "border": "start", "class": "mb-4"},
             "text": last_run},
            {"component": "VRow", "props": {"class": "mb-2"}, "content": [
                {"component": "VCol", "props": {"cols": 12, "sm": 4}, "content": [{"component": "VCard", "props": {"variant": "outlined", "class": "h-100"}, "content": [{"component": "VCardText", "content": [self._line(f"已记录 STRM\n{known}", "text-subtitle-1 font-weight-medium")]}]}]},
                {"component": "VCol", "props": {"cols": 12, "sm": 4}, "content": [{"component": "VCard", "props": {"variant": "outlined", "class": "h-100"}, "content": [{"component": "VCardText", "content": [self._line(f"待处理通知\n{pending}", "text-subtitle-1 font-weight-medium")]}]}]},
                {"component": "VCol", "props": {"cols": 12, "sm": 4}, "content": [{"component": "VCard", "props": {"variant": "outlined", "class": "h-100"}, "content": [{"component": "VCardText", "content": [self._line(f"单轮上限\n{batch}", "text-subtitle-1 font-weight-medium")]}]}]},
            ]},
            {"component": "h3", "props": {"class": "mb-3 mt-2"}, "text": "监控目录"},
        ]
        for root in roots:
            record = state.get(str(root))
            detail = "等待首次扫描建立基线" if record is None else f"已记录 {len(record.get('known', []))} 个文件 · 待处理 {len(record.get('pending', {}))} 条"
            content.append({
                "component": "VCard",
                "props": {"variant": "outlined", "class": "mb-3"},
                "content": [{"component": "VCardText", "content": [self._line(str(root)), self._line(detail, "text-caption text-medium-emphasis")]}],
            })
        if not roots:
            content.append(self._line("请打开配置，填写 MP 容器内的绝对监控目录并启用插件。", "text-medium-emphasis"))
        content.extend([
            {"component": "h3", "props": {"class": "my-3"}, "text": "通知设置"},
            self._line(f"等待 NFO/封面：{wait} 秒 · 每轮最多通知：{batch} 条"),
            self._line(f"首次扫描回溯：{initial_window} 秒 · 升级补漏窗口：{recovery_window} 秒"),
            self._line(f"通知渠道：{config.get('channel') or '跟随 MP 通知配置'}"),
            self._line("显示内容：" + ("、".join(label for key, label in (("image", "封面"), ("year", "年份"), ("actors", "演员"), ("tags", "标签"), ("filename", "文件名")) if config.get(key, True)) or "仅标题")),
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal", "class": "mt-4"},
             "text": "首次扫描只记录存量文件；已发送记录和待处理队列会持久化。这里的“已入库”仅表示 STRM 与 NFO 已就绪，不代表 Plex/Emby 已完成扫描。"},
        ])
        return [{"component": "VCardText", "content": content}]

    def get_api(self) -> List[dict]:
        """当前插件不暴露额外 API。"""
        return []

    @staticmethod
    def get_command() -> List[dict]:
        """当前插件不注册聊天命令。"""
        return []

    def stop_service(self) -> None:
        """停用后续轮询，已进入发送流程的调用由锁自然收尾。"""
        with self._lock:
            self._enabled = False
