"""Project scanner for discovering and characterizing C/H source files."""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Set


DEFAULT_EXCLUDED_DIRS: Set[str] = {
    ".git",
    ".svn",
    ".hg",
    ".vscode",
    ".idea",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "CMakeFiles",
}

C_KEYWORDS: Set[str] = {
    "auto", "break", "case", "char", "const", "continue", "default", "do",
    "double", "else", "enum", "extern", "float", "for", "goto", "if",
    "inline", "int", "long", "register", "restrict", "return", "short",
    "signed", "sizeof", "static", "struct", "switch", "typedef", "union",
    "unsigned", "void", "volatile", "while", "_Bool", "_Complex", "_Imaginary",
}


def strip_c_comments_and_strings(code: str) -> str:
    """Replace C comments and string/char literals with spaces while preserving newlines."""
    result: List[str] = []
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""

        # Line comment
        if ch == "/" and nxt == "/":
            result.append("  ")
            i += 2
            while i < n and code[i] != "\n":
                result.append(" ")
                i += 1
            continue

        # Block comment
        if ch == "/" and nxt == "*":
            result.append("  ")
            i += 2
            while i < n:
                if code[i] == "*" and i + 1 < n and code[i + 1] == "/":
                    result.append("  ")
                    i += 2
                    break
                result.append("\n" if code[i] == "\n" else " ")
                i += 1
            continue

        # String literal
        if ch == '"':
            result.append(" ")
            i += 1
            while i < n:
                if code[i] == "\\" and i + 1 < n:
                    result.append("\n" if code[i + 1] == "\n" else "  ")
                    i += 2
                    continue
                if code[i] == '"':
                    result.append(" ")
                    i += 1
                    break
                result.append("\n" if code[i] == "\n" else " ")
                i += 1
            continue

        # Char literal
        if ch == "'":
            result.append(" ")
            i += 1
            while i < n:
                if code[i] == "\\" and i + 1 < n:
                    result.append("  ")
                    i += 2
                    continue
                if code[i] == "'":
                    result.append(" ")
                    i += 1
                    break
                result.append("\n" if code[i] == "\n" else " ")
                i += 1
            continue

        result.append(ch)
        i += 1

    return "".join(result)


def read_text_file(path: str) -> str:
    """Read a C/H source file with UTF-8 fallback to latin-1."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except UnicodeDecodeError:
        with open(path, "r", encoding="latin-1") as f:
            return f.read()


def is_main_function_name(func_name: str) -> bool:
    """Return True if a function name represents a main entry point."""
    lower = func_name.lower()
    return lower == "main" or lower.endswith("_main") or lower.startswith("main_")


def is_isr_function_name(func_name: str) -> bool:
    """Return True if a function name represents an interrupt service routine."""
    lower = func_name.lower()
    return (
        "isr" in lower
        or "interrupt" in lower
        or "_irq" in lower
        or lower.startswith("irq_")
        or "handler" in lower
    )


class ProjectScanner:
    """Scan a C project directory and extract structural metadata."""

    _FUNC_DEF_PATTERN = re.compile(
        r"(?:^|\n)\s*"
        r"(?:(?:static|inline|extern|volatile|const|unsigned|signed|struct|enum|union)\s+)*"
        r"[A-Za-z_][A-Za-z0-9_]*[\s\*]+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*\{"
    )
    _LOCAL_INCLUDE_PATTERN = re.compile(r'^\s*#\s*include\s*"([^"]+)"', re.MULTILINE)
    _SYSTEM_INCLUDE_PATTERN = re.compile(r"^\s*#\s*include\s*<([^>]+)>", re.MULTILINE)

    def __init__(self, project_path: str, excluded_dirs: Optional[Set[str]] = None):
        if not project_path:
            raise ValueError("project_path must not be empty")
        self.project_path = os.path.abspath(project_path)
        self.excluded_dirs = set(DEFAULT_EXCLUDED_DIRS)
        if excluded_dirs:
            self.excluded_dirs.update(excluded_dirs)
        self._cached_structure: Optional[Dict[str, Any]] = None

    def scan_files(self) -> Dict[str, List[str]]:
        """Walk the project directory and return sorted lists of C and H file paths."""
        if not os.path.isdir(self.project_path):
            raise FileNotFoundError(f"Project directory does not exist: {self.project_path}")

        c_files: List[str] = []
        h_files: List[str] = []

        for root, dirs, files in os.walk(self.project_path):
            dirs[:] = sorted(
                d for d in dirs if d not in self.excluded_dirs and not d.startswith(".")
            )
            for filename in sorted(files):
                if filename.startswith("."):
                    continue
                full_path = os.path.join(root, filename)
                lower = filename.lower()
                if lower.endswith(".c"):
                    c_files.append(full_path)
                elif lower.endswith(".h"):
                    h_files.append(full_path)

        c_files.sort(key=lambda p: os.path.relpath(p, self.project_path))
        h_files.sort(key=lambda p: os.path.relpath(p, self.project_path))
        return {"c_files": c_files, "h_files": h_files}

    def _extract_defined_functions(self, code: str) -> List[str]:
        sanitized = strip_c_comments_and_strings(code)
        funcs: List[str] = []
        for match in self._FUNC_DEF_PATTERN.finditer(sanitized):
            name = match.group(1)
            if name not in C_KEYWORDS and name not in funcs:
                funcs.append(name)
        return funcs

    def _extract_includes(self, code: str) -> Dict[str, List[str]]:
        # Only strip comments so #include "file.h" strings stay intact.
        no_block_comments = re.sub(r"/\*.*?\*/", "", code, flags=re.DOTALL)
        no_comments = re.sub(r"//[^\n]*", "", no_block_comments)
        local_inc = self._LOCAL_INCLUDE_PATTERN.findall(no_comments)
        system_inc = self._SYSTEM_INCLUDE_PATTERN.findall(no_comments)
        return {"local": local_inc, "system": system_inc}

    def analyze_project_structure(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Analyze C/H files, sizes, line counts, entry points, and directory layout."""
        if self._cached_structure is not None and not force_refresh:
            return self._cached_structure

        scanned = self.scan_files()
        c_files = scanned["c_files"]
        h_files = scanned["h_files"]

        total_size = 0
        total_lines = 0
        main_files: List[str] = []
        isr_files: List[str] = []
        file_sizes: List[List[Any]] = []
        directories: Set[str] = set()
        file_details: Dict[str, Dict[str, Any]] = {}

        for file_path in c_files + h_files:
            rel_path = os.path.relpath(file_path, self.project_path)
            rel_dir = os.path.dirname(rel_path)
            directories.add(rel_dir if rel_dir else ".")

            size = os.path.getsize(file_path)
            content = read_text_file(file_path)
            line_count = len(content.splitlines())
            includes = self._extract_includes(content)
            defined_funcs = self._extract_defined_functions(content) if file_path.endswith(".c") else []
            has_main = any(is_main_function_name(fn) for fn in defined_funcs)
            has_isr = any(is_isr_function_name(fn) for fn in defined_funcs)

            total_size += size
            total_lines += line_count
            file_sizes.append([file_path, size])

            if file_path.endswith(".c"):
                if has_main:
                    main_files.append(file_path)
                if has_isr:
                    isr_files.append(file_path)

            file_details[rel_path] = {
                "path": file_path,
                "rel_path": rel_path,
                "type": "c" if file_path.endswith(".c") else "h",
                "size": size,
                "lines": line_count,
                "has_main": has_main,
                "has_isr": has_isr,
                "functions": defined_funcs,
                "includes": includes,
            }

        largest_files = sorted(file_sizes, key=lambda item: (-item[1], item[0]))

        structure: Dict[str, Any] = {
            "project_path": self.project_path,
            "c_files": c_files,
            "h_files": h_files,
            "total_files": len(c_files) + len(h_files),
            "total_size": total_size,
            "total_lines": total_lines,
            "main_files": main_files,
            "isr_files": isr_files,
            "largest_files": largest_files,
            "directories": sorted(directories),
            "file_details": file_details,
        }
        self._cached_structure = structure
        return structure
