#!/usr/bin/env -S uv run --script
################################################################
# Copyright (c) 2026 Witalis Domitrz <witekdomitrz@gmail.com>
# AGPL License
################################################################
#
# /// script
# dependencies = [
#     "pygls",
#     "typing-extensions",
# ]
# ///

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, cast

from lsprotocol import types
from pygls.lsp.server import LanguageServer
from pygls.uris import to_fs_path
from typing_extensions import Self


@dataclass(frozen=True, kw_only=True)
class CompletionConfig:
    include_extension: bool = True
    extension_on_import: bool = False
    trigger_outside_strings: bool = False
    disable_up_one_folder: bool = True
    enable_folder_trailing_slash: bool = True
    use_backslash: bool = False
    use_single_backslash: bool = False
    path_separators: str = " \t({["


@dataclass(frozen=True, kw_only=True)
class PathContext:
    line: str
    position: int
    user_path: str
    name_prefix: str
    inside_quotes: bool

    @classmethod
    def from_line(cls, line: str, position: int, config: CompletionConfig) -> Self:
        user_path = PathParser.user_path(line, position, config.path_separators)
        return cls(
            line=line,
            position=position,
            user_path=user_path,
            name_prefix=PathParser.name_prefix(user_path),
            inside_quotes=PathParser.is_inside_quotes(line, position),
        )

    def should_provide(self, config: CompletionConfig) -> bool:
        return config.trigger_outside_strings or self.inside_quotes

    def should_use_backslash(self, config: CompletionConfig) -> bool:
        if config.use_backslash:
            return True

        path_parts = self.user_path.replace("\\", "/").split("/")
        backslash_parts = self.user_path.split("\\")
        return "\\" in self.user_path and len(path_parts) == len(backslash_parts)

    def should_use_single_backslash(self, config: CompletionConfig) -> bool:
        if config.use_single_backslash:
            return True

        if not self.inside_quotes:
            return True

        for index in range(self.position - 1, 0, -1):
            if self.line[index] in {"'", '"', "`"} and self.line[index - 1] == "r":
                return True

        return False

    def extension_enabled(self, config: CompletionConfig) -> bool:
        if "require" in self.line or "import" in self.line:
            return config.extension_on_import
        return config.include_extension

    def needs_leading_separator(self) -> bool:
        return self.user_path in {".", "..", "~"}


class PathParser:
    @staticmethod
    def is_inside_quotes(line: str, position: int) -> bool:
        """
        >>> PathParser.is_inside_quotes('import "./src', 13)
        True
        >>> PathParser.is_inside_quotes('import "./src"', 14)
        False
        >>> PathParser.is_inside_quotes("plain ./src", 11)
        False
        """
        quotes = {"'": 0, '"': 0, "`": 0}
        for index, char in enumerate(line[:position]):
            if char not in quotes:
                continue
            if index > 0 and line[index - 1] == "\\":
                continue
            quotes[char] = 0 if quotes[char] else 1
        return any(quotes.values())

    @staticmethod
    def user_path(line: str, position: int, path_separators: str) -> str:
        """
        >>> PathParser.user_path('import "./src/mo', 16, " \\t({[")
        './src/mo'
        >>> PathParser.user_path('url(assets/im', 13, " \\t({[")
        'assets/im'
        >>> line = r'"C:\\Users\\Wi'
        >>> PathParser.user_path(line, len(line), " \\t({[") == r"C:\\Users\\Wi"
        True
        """
        last_quote = -1
        last_separator = -1

        index = 0
        while index < position:
            char = line[index]
            if char == "\\":
                index += 2
                continue
            if char in path_separators:
                last_separator = index
                index += 1
                continue
            if char in {"'", '"', "`"}:
                last_quote = index
            index += 1

        start_position = last_quote if last_quote != -1 else last_separator
        return line[start_position + 1 : position]

    @staticmethod
    def name_prefix(user_path: str) -> str:
        """
        >>> PathParser.name_prefix("./src/mo")
        'mo'
        >>> PathParser.name_prefix("./src/")
        ''
        >>> PathParser.name_prefix(r".\\src\\mo")
        'mo'
        >>> PathParser.name_prefix("..")
        ''
        >>> PathParser.name_prefix("~")
        ''
        """
        if user_path in {".", "..", "~"}:
            return ""
        if user_path.endswith(("/", "\\")):
            return ""
        return user_path.replace("\\", "/").rsplit("/", maxsplit=1)[-1]


def context_path_is_dir_marker(user_path: str) -> bool:
    return user_path in {".", "..", "~"}


@dataclass(frozen=True, kw_only=True)
class Candidate:
    path: Path
    is_dir: bool

    @property
    def name(self) -> str:
        return self.path.name


@dataclass(frozen=True, kw_only=True)
class CompletionEngine:
    BACKSLASH_LOOKBEHIND: ClassVar[int] = 2

    config: CompletionConfig
    document_path: Path
    workspace_root: Path | None

    def complete(self, line: str, position: int) -> list[types.CompletionItem]:
        """
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     root = Path(tmp)
        ...     _ = (root / "src").mkdir()
        ...     _ = (root / "src" / "main.py").write_text("")
        ...     engine = CompletionEngine(
        ...         config=CompletionConfig(),
        ...         document_path=root / "app.py",
        ...         workspace_root=root,
        ...     )
        ...     [item.label for item in engine.complete('import "./s', 11)]
        ['src/']
        """
        context = PathContext.from_line(line, position, self.config)
        if not context.should_provide(self.config):
            return []

        folder = self.folder_for(context.user_path)
        if folder is None:
            return []

        candidates = self.candidates(folder)
        items = [
            self.completion_item(candidate, context)
            for candidate in candidates
            if candidate.name.startswith(context.name_prefix)
        ]

        if not self.config.disable_up_one_folder:
            items.insert(
                0,
                types.CompletionItem(
                    label="..",
                    kind=types.CompletionItemKind.Folder,
                    sort_text="0",
                    insert_text="../",
                ),
            )

        return items

    def folder_for(self, user_path: str) -> Path | None:
        """
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as tmp:
        ...     root = Path(tmp)
        ...     _ = (root / "pkg").mkdir()
        ...     engine = CompletionEngine(
        ...         config=CompletionConfig(),
        ...         document_path=root / "pkg" / "file.py",
        ...         workspace_root=root,
        ...     )
        ...     engine.folder_for("./mod.py") == root / "pkg"
        ...     engine.folder_for("/src") == root
        ...     engine.folder_for("..") == root
        ...     engine.folder_for("~user") is None
        True
        True
        True
        True
        """
        inserted_path = user_path.replace("\\", os.sep)
        current_dir = self.document_path.parent

        if inserted_path == "~":
            candidate = Path.home()
        elif inserted_path.startswith("~/"):
            candidate = Path.home() / inserted_path[2:]
        elif inserted_path.startswith("~"):
            return None
        elif Path(inserted_path).is_absolute():
            base = self.workspace_root if self.workspace_root is not None else Path("/")
            candidate = (
                base / inserted_path.lstrip("/\\")
                if self.workspace_root is not None
                else Path(inserted_path)
            )
        else:
            candidate = current_dir / inserted_path

        if not user_path.endswith(("/", "\\")) and not context_path_is_dir_marker(
            user_path
        ):
            candidate = candidate.parent

        try:
            if candidate.exists() and candidate.is_dir():
                return candidate.resolve()
        except OSError:
            return None
        return None

    @staticmethod
    def candidates(folder: Path) -> list[Candidate]:
        try:
            items = [
                Candidate(path=path, is_dir=path.is_dir()) for path in folder.iterdir()
            ]
        except OSError:
            return []
        return sorted(items, key=lambda item: (not item.is_dir, item.name.casefold()))

    def completion_item(
        self, candidate: Candidate, context: PathContext
    ) -> types.CompletionItem:
        use_backslash = context.should_use_backslash(self.config)
        separator = "\\" if use_backslash else "/"
        insert_text = self.insert_text(candidate, context, separator)
        kind = (
            types.CompletionItemKind.Folder
            if candidate.is_dir
            else types.CompletionItemKind.File
        )
        label = candidate.name + separator if candidate.is_dir else candidate.name
        return types.CompletionItem(
            label=label,
            kind=kind,
            detail=str(candidate.path),
            sort_text=("d" if candidate.is_dir else "f") + candidate.name.casefold(),
            insert_text=insert_text,
        )

    def insert_text(
        self, candidate: Candidate, context: PathContext, separator: str
    ) -> str:
        if candidate.is_dir or context.extension_enabled(self.config):
            text = candidate.name
        else:
            text = candidate.path.stem

        if context.name_prefix:
            text = text[len(context.name_prefix) :]

        if context.needs_leading_separator():
            text = separator + text

        if candidate.is_dir and self.config.enable_folder_trailing_slash:
            text += separator

        if (
            not context.name_prefix
            and separator == "\\"
            and context.inside_quotes
            and not context.should_use_single_backslash(self.config)
            and context.position >= self.BACKSLASH_LOOKBEHIND
            and context.line[context.position - self.BACKSLASH_LOOKBEHIND] != "\\"
        ):
            text = "\\" + text

        return text


class PathAutocompleteServer(LanguageServer):
    NAME: ClassVar[str] = "path-autocomplete-lsp"
    VERSION: ClassVar[str] = "0.1.0"

    def __init__(self) -> None:
        super().__init__(  # pyright: ignore[reportUnknownMemberType]
            self.NAME,
            self.VERSION,
            text_document_sync_kind=types.TextDocumentSyncKind.Incremental,
        )
        self.config: CompletionConfig = CompletionConfig()

    def workspace_root(self) -> Path | None:
        root_path = self.workspace.root_path
        if root_path:
            return Path(root_path)
        root_uri = self.workspace.root_uri
        if root_uri:
            root_fs_path = to_fs_path(root_uri)
            if root_fs_path is not None:
                return Path(root_fs_path)
        return None

    def document_path(self, uri: str) -> Path:
        fs_path = to_fs_path(uri)
        if fs_path is None:
            return Path(uri)
        return Path(fs_path)


server = PathAutocompleteServer()


@server.feature(
    types.TEXT_DOCUMENT_COMPLETION,
    types.CompletionOptions(trigger_characters=["/", "\\"]),
)
def completions(
    ls: PathAutocompleteServer,
    params: types.CompletionParams,
) -> list[types.CompletionItem]:
    document = ls.workspace.get_text_document(params.text_document.uri)
    position = document.position_from_client_units(params.position)
    line = document.lines[position.line]
    engine = CompletionEngine(
        config=ls.config,
        document_path=ls.document_path(params.text_document.uri),
        workspace_root=ls.workspace_root(),
    )
    return engine.complete(line, position.character)


@dataclass(frozen=True, kw_only=True)
class Args:
    tcp: bool
    host: str
    port: int

    @classmethod
    def from_args(cls, argv: list[str] | None = None) -> Self:
        parser = argparse.ArgumentParser()
        _ = parser.add_argument("--tcp", action="store_true")
        _ = parser.add_argument("--host", type=str, default="127.0.0.1")
        _ = parser.add_argument("--port", type=int, default=2087)
        args = parser.parse_args(argv)
        return cls(
            tcp=cast(bool, args.tcp),
            host=cast(str, args.host),
            port=cast(int, args.port),
        )

    def run(self) -> int:
        if self.tcp:
            server.start_tcp(self.host, self.port)
        else:
            server.start_io()
        return 0


if __name__ == "__main__":
    raise SystemExit(Args.from_args().run())
