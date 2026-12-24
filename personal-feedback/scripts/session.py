#!/usr/bin/env python3
"""Facts about a Claude Code session, its readable transcript and the feedback store.

    session.py info   [--session ID]                 facts for the header of a feedback record
    session.py render [--session ID] [--full]        transcript as numbered Markdown parts;
                                                      --full keeps tool inputs and results whole
    session.py new    <slug> [--session ID]          path for a new feedback record
    session.py list                                   records waiting in the inbox
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterator

PROJECTS_DIR = Path.home() / ".claude" / "projects"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
HOST_SESSION_ENV = "CLAUDE_CODE_HOST_SESSION_ID"
STORE_ENV = "PERSONAL_FEEDBACK_DIR"
DEFAULT_STORE = Path.home() / "Obsidian" / "Other" / "Claude feedback"
TRANSCRIPT_CACHE = Path.home() / ".claude" / "cache" / "personal-feedback"

STORE_README = """# Фидбэк агентам Claude Code

Сюда скиллы `personal-feedback` и `personal-analysis` складывают замечания и похвалу Макса о работе агентов.

- `inbox/` — неразобранные записи, одна запись — один файл.
- `done/` — разобранные. Разобрал запись — впиши в её шапку `status: done` и `resolution: <что изменено и где>`,
  потом перенеси файл сюда.

Запись самодостаточна: в ней дословные реплики, путь к транскрипту сессии и источник поведения агента.
"""


class SessionNotFound(Exception):
    pass


class StoreUnavailable(Exception):
    pass


@dataclass
class Session:
    session_id: str
    transcript: Path

    @property
    def project_dir(self) -> Path:
        return self.transcript.parent

    @property
    def memory_dir(self) -> Path | None:
        candidate = self.project_dir / "memory"
        return candidate if candidate.is_dir() else None

    @property
    def subagents_dir(self) -> Path:
        return self.project_dir / self.session_id / "subagents"

    @property
    def subagent_transcripts(self) -> list[Path]:
        return sorted(self.subagents_dir.glob("*.jsonl"))

    def entries(self) -> Iterator[dict]:
        with self.transcript.open(encoding="utf-8") as lines:
            for line in lines:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


class SessionLocator:
    def __init__(self, projects_dir: Path = PROJECTS_DIR):
        self._projects_dir = projects_dir

    def locate(self, session_id: str | None) -> Session:
        session_id = session_id or os.environ.get(SESSION_ENV)
        if not session_id:
            raise SessionNotFound(
                f"нет id сессии: переменная {SESSION_ENV} пуста, передай --session <id>"
            )
        matches = list(self._projects_dir.glob(f"*/{session_id}.jsonl"))
        if not matches:
            raise SessionNotFound(f"транскрипт сессии {session_id} не найден в {self._projects_dir}")
        return Session(session_id, max(matches, key=lambda path: path.stat().st_mtime))


@dataclass
class SessionFacts:
    title: str = ""
    cwd: str = ""
    git_branches: list[str] = field(default_factory=list)
    started: str = ""
    user_messages: int = 0
    compactions: int = 0
    skills: list[str] = field(default_factory=list)

    @classmethod
    def read(cls, session: Session) -> "SessionFacts":
        facts = cls()
        for entry in session.entries():
            kind = entry.get("type")
            if kind == "custom-title":
                facts.title = entry.get("customTitle") or entry.get("title") or facts.title
            if entry.get("cwd") and not facts.cwd:
                facts.cwd = entry["cwd"]
            branch = entry.get("gitBranch")
            if branch and branch not in facts.git_branches:
                facts.git_branches.append(branch)
            if entry.get("timestamp") and not facts.started:
                facts.started = local_time(entry["timestamp"])
            if entry.get("isCompactSummary"):
                facts.compactions += 1
            if kind == "user" and not entry.get("isMeta") and Blocks(entry).texts():
                facts.user_messages += 1
            if kind == "assistant":
                for block in Blocks(entry).of_type("tool_use"):
                    skill = block.get("input", {}).get("skill") if block.get("name") == "Skill" else None
                    if skill and skill not in facts.skills:
                        facts.skills.append(skill)
        return facts


class Blocks:
    def __init__(self, entry: dict):
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        self._blocks = [block for block in content or [] if isinstance(block, dict)]

    def of_type(self, block_type: str) -> list[dict]:
        return [block for block in self._blocks if block.get("type") == block_type]

    def texts(self) -> list[str]:
        cleaned = (strip_reminders(block.get("text", "")) for block in self.of_type("text"))
        return [text for text in cleaned if text]


def strip_reminders(text: str) -> str:
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()


def local_time(timestamp: str) -> str:
    try:
        moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return timestamp
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def shorten(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}… [ещё {len(text) - limit} символов]"


class ToolCallSummary:
    _KEY_INPUTS = ("command", "file_path", "skill", "description", "pattern", "query", "url", "prompt")

    def __init__(self, input_limit: int = 400):
        self._input_limit = input_limit

    def describe(self, block: dict) -> str:
        tool_input = block.get("input") or {}
        parts = [
            f"{key}={shorten(str(tool_input[key]), self._input_limit)}"
            for key in self._KEY_INPUTS
            if tool_input.get(key)
        ]
        if not parts and tool_input:
            parts = [shorten(json.dumps(tool_input, ensure_ascii=False), self._input_limit)]
        return f"{block.get('name', '?')}: " + "; ".join(parts)


class TranscriptRenderer:
    """Turns a session's JSONL into Markdown messages numbered [N], which a record can cite."""

    _RELAY_MARKERS = ("<relay", "<cited", "<command-name>")

    def __init__(self, result_limit: int = 500, meta_limit: int = 600, input_limit: int = 400):
        self._result_limit = result_limit
        self._meta_limit = meta_limit
        self._tools = ToolCallSummary(input_limit)

    @classmethod
    def untruncated(cls) -> "TranscriptRenderer":
        return cls(sys.maxsize, sys.maxsize, sys.maxsize)

    def messages(self, session: Session) -> Iterator[str]:
        number = 0
        for entry in session.entries():
            if entry.get("isSidechain"):
                continue
            body = self._render(entry)
            if body:
                number += 1
                when = local_time(entry.get("timestamp", ""))
                yield f"## [{number}] {self._author(entry)} — {when}\n\n{body}\n"

    def _author(self, entry: dict) -> str:
        if entry.get("type") == "assistant":
            return "Агент"
        if entry.get("isCompactSummary"):
            return "Сжатие контекста"
        if entry.get("isMeta"):
            return "Система"
        return "Макс" if Blocks(entry).texts() else "Результат инструмента"

    def _render(self, entry: dict) -> str:
        blocks = Blocks(entry)
        if entry.get("type") == "assistant":
            lines = blocks.texts()
            lines += [f"> 🔧 {self._tools.describe(block)}" for block in blocks.of_type("tool_use")]
            return "\n\n".join(lines)
        if entry.get("type") != "user":
            return ""
        results = [self._result(block) for block in blocks.of_type("tool_result")]
        texts = [self._user_text(entry, text) for text in blocks.texts()]
        return "\n\n".join(results + texts)

    def _user_text(self, entry: dict, text: str) -> str:
        if entry.get("isCompactSummary"):
            return "Здесь контекст сессии был сжат: агент дальше видел только пересказ предыдущего."
        machine_written = entry.get("isMeta") and not any(marker in text for marker in self._RELAY_MARKERS)
        return shorten(text, self._meta_limit) if machine_written else text

    def _result(self, block: dict) -> str:
        content = block.get("content")
        if isinstance(content, list):
            content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
        mark = "⚠️ ошибка" if block.get("is_error") else "↩︎"
        quoted = shorten(str(content or ""), self._result_limit).replace("\n", "\n> ")
        return f"> {mark} {quoted}"


class PartWriter:
    def __init__(self, directory: Path, part_bytes: int):
        self._directory = directory
        self._part_bytes = part_bytes

    def write(self, messages: Iterator[str]) -> list[Path]:
        self._directory.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        chunk: list[str] = []
        size = 0
        for message in messages:
            if chunk and size + len(message.encode()) > self._part_bytes:
                paths.append(self._flush(chunk, len(paths) + 1))
                chunk, size = [], 0
            chunk.append(message)
            size += len(message.encode())
        if chunk:
            paths.append(self._flush(chunk, len(paths) + 1))
        return paths

    def _flush(self, chunk: list[str], index: int) -> Path:
        path = self._directory / f"part-{index:02d}.md"
        path.write_text("\n".join(chunk), encoding="utf-8")
        return path


class FeedbackStore:
    def __init__(self) -> None:
        override = os.environ.get(STORE_ENV)
        self.root = Path(override) if override else DEFAULT_STORE
        self._cache = Path(override) / ".cache" if override else TRANSCRIPT_CACHE

    @property
    def inbox(self) -> Path:
        return self.root / "inbox"

    def prepare(self) -> None:
        if not self.root.parent.is_dir():
            raise StoreUnavailable(f"нет папки {self.root.parent}: хранилище фидбэка лежит в волте Obsidian")
        self.inbox.mkdir(parents=True, exist_ok=True)
        (self.root / "done").mkdir(exist_ok=True)
        readme = self.root / "README.md"
        if not readme.exists():
            readme.write_text(STORE_README, encoding="utf-8")

    def new_record_path(self, slug: str, now: datetime) -> Path:
        self.prepare()
        slug = re.sub(r"[^\w-]+", "-", slug.lower(), flags=re.U).strip("-") or "record"
        stem = f"{now:%Y-%m-%d-%H%M}-{slug[:60]}"
        path = self.inbox / f"{stem}.md"
        suffix = 2
        while path.exists():
            path = self.inbox / f"{stem}-{suffix}.md"
            suffix += 1
        return path

    def transcript_cache(self, session: Session) -> Path:
        return self._cache / session.session_id

    def waiting(self) -> list[Path]:
        return sorted(self.inbox.glob("*.md")) if self.inbox.is_dir() else []


class Cli:
    def __init__(self) -> None:
        self._locator = SessionLocator()
        self._store = FeedbackStore()

    def run(self, argv: list[str]) -> int:
        args = self._parser().parse_args(argv)
        try:
            return getattr(self, f"_{args.command}")(args)
        except (SessionNotFound, StoreUnavailable) as error:
            print(f"ОШИБКА: {error}", file=sys.stderr)
            return 1

    def _parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        commands = parser.add_subparsers(dest="command", required=True)
        for name in ("info", "render", "new"):
            command = commands.add_parser(name)
            command.add_argument("--session")
            if name == "render":
                command.add_argument("--part-kb", type=int, default=36)
                command.add_argument("--full", action="store_true")
            if name == "new":
                command.add_argument("slug")
        commands.add_parser("list")
        return parser

    def _info(self, args: argparse.Namespace) -> int:
        session = self._locator.locate(args.session)
        facts = SessionFacts.read(session)
        self._store.prepare()
        rows = {
            "now": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "session": session.session_id,
            "app_session": os.environ.get(HOST_SESSION_ENV, "") if not args.session else "",
            "title": facts.title,
            "transcript": session.transcript,
            "cwd": facts.cwd,
            "git_branches": ", ".join(facts.git_branches),
            "started": facts.started,
            "user_messages": facts.user_messages,
            "compactions": facts.compactions,
            "skills_used": ", ".join(facts.skills),
            "subagent_transcripts": session.subagents_dir if session.subagent_transcripts else "",
            "memory_dir": session.memory_dir or "",
            "feedback_inbox": self._store.inbox,
        }
        for key, value in rows.items():
            print(f"{key}: {value}")
        return 0

    def _render(self, args: argparse.Namespace) -> int:
        session = self._locator.locate(args.session)
        cache = self._store.transcript_cache(session)
        renderer = TranscriptRenderer.untruncated() if args.full else TranscriptRenderer()
        writer = PartWriter(cache / "full" if args.full else cache, args.part_kb * 1024)
        parts = writer.write(renderer.messages(session))
        print(f"parts: {len(parts)}")
        for part in parts:
            print(f"{part}  ({part.stat().st_size // 1024} КБ)")
        return 0

    def _new(self, args: argparse.Namespace) -> int:
        self._locator.locate(args.session)
        print(self._store.new_record_path(args.slug, datetime.now()))
        return 0

    def _list(self, _: argparse.Namespace) -> int:
        for record in self._store.waiting():
            print(record)
        return 0


if __name__ == "__main__":
    sys.exit(Cli().run(sys.argv[1:]))
