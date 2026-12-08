"""Cross-file dependency and shared-variable race risk analyzer for C projects."""

from __future__ import annotations

import os
import re
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple

from preprocessing.core.project_scanner import (
    C_KEYWORDS,
    ProjectScanner,
    is_isr_function_name,
    is_main_function_name,
    read_text_file,
    strip_c_comments_and_strings,
)


class CrossFileAnalyzer:
    """Analyze includes, symbols, cross-file calls, and shared-variable race risks."""

    _LOCAL_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*"([^"]+)"', re.MULTILINE)
    _SYSTEM_INCLUDE_RE = re.compile(r"^\s*#\s*include\s*<([^>]+)>", re.MULTILINE)
    _FUNC_HEADER_RE = re.compile(
        r"^(?P<ret>(?:(?:static|inline|extern|volatile|const|unsigned|signed|struct|enum|union)\s+)*"
        r"[A-Za-z_][A-Za-z0-9_]*(?:[\s\*]+))"
        r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*"
        r"\((?P<params>[^;{}]*)\)\s*$",
        re.DOTALL,
    )
    _CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")

    def __init__(self, project_path: str):
        self.project_path = os.path.abspath(project_path)
        self.scanner = ProjectScanner(self.project_path)
        self._last_analysis: Optional[Dict[str, Any]] = None

    @staticmethod
    def _line_number_at(text: str, pos: int) -> int:
        return text.count("\n", 0, pos) + 1

    def _resolve_local_include(
        self,
        including_file: str,
        inc_target: str,
        rel_h_set: Set[str],
        basename_to_rel: Dict[str, List[str]],
    ) -> Optional[str]:
        """Resolve a #include \"...\" target to a project-relative path if present."""
        base_dir = os.path.dirname(including_file)
        candidates = [
            os.path.normpath(os.path.join(base_dir, inc_target)),
            os.path.normpath(os.path.join(self.project_path, inc_target)),
        ]
        for cand in candidates:
            if os.path.isfile(cand):
                rel = os.path.relpath(cand, self.project_path)
                if not rel.startswith(".."):
                    return rel
        norm_target = os.path.normpath(inc_target)
        if norm_target in rel_h_set:
            return norm_target
        matches = basename_to_rel.get(os.path.basename(inc_target), [])
        if len(matches) == 1:
            return matches[0]
        return None

    @staticmethod
    def _remove_preprocessor_lines(sanitized: str) -> str:
        """Blank out preprocessor directives while keeping exact line numbers."""
        out_lines: List[str] = []
        in_continuation = False
        for line in sanitized.splitlines():
            stripped = line.lstrip()
            if in_continuation or stripped.startswith("#"):
                out_lines.append("")
                in_continuation = line.rstrip().endswith("\\")
            else:
                out_lines.append(line)
        return "\n".join(out_lines)

    def _parse_top_level_items(
        self, sanitized_no_pp: str
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Parse top-level function definitions, function declarations, and global variables.
        Returns (func_defs, func_decls, global_vars).
        """
        func_defs: List[Dict[str, Any]] = []
        func_decls: List[Dict[str, Any]] = []
        global_vars: List[Dict[str, Any]] = []

        n = len(sanitized_no_pp)
        i = 0
        stmt_start = 0
        depth = 0
        paren_depth = 0

        while i < n:
            ch = sanitized_no_pp[i]
            if ch == "(":
                paren_depth += 1
                i += 1
                continue
            if ch == ")":
                paren_depth = max(0, paren_depth - 1)
                i += 1
                continue

            if ch == "{" and depth == 0 and paren_depth == 0:
                header_raw = sanitized_no_pp[stmt_start:i]
                header = header_raw.strip()

                # Find matching closing brace
                body_start = i
                depth = 1
                j = i + 1
                while j < n and depth > 0:
                    if sanitized_no_pp[j] == "{":
                        depth += 1
                    elif sanitized_no_pp[j] == "}":
                        depth -= 1
                    j += 1
                body_end = j

                # Decide if this is a function definition or aggregate/initializer block
                if (
                    header
                    and not header.startswith(("struct", "union", "enum", "typedef"))
                    and "=" not in header
                ):
                    m = self._FUNC_HEADER_RE.match(header)
                    if m and m.group("name") not in C_KEYWORDS:
                        name = m.group("name")
                        ret = " ".join(m.group("ret").split())
                        params = " ".join(m.group("params").split())
                        leading_ws = len(header_raw) - len(header_raw.lstrip())
                        start_line = self._line_number_at(sanitized_no_pp, stmt_start + leading_ws)
                        end_line = self._line_number_at(sanitized_no_pp, max(body_start, body_end - 1))
                        func_defs.append(
                            {
                                "name": name,
                                "return_type": ret,
                                "params": params,
                                "is_static": bool(re.search(r"\bstatic\b", ret)),
                                "is_main": is_main_function_name(name),
                                "is_isr": is_isr_function_name(name),
                                "start_line": start_line,
                                "end_line": end_line,
                                "body_start": body_start + 1,
                                "body_end": body_end - 1,
                            }
                        )
                        i = body_end
                        stmt_start = body_end
                        continue

                # If it was a struct/enum/initializer (e.g., `int arr[] = {1, 2};`), keep scanning until ';'
                i = body_end
                continue

            if ch == ";" and depth == 0 and paren_depth == 0:
                stmt_raw = sanitized_no_pp[stmt_start:i]
                stmt = stmt_raw.strip()
                if stmt:
                    leading_ws = len(stmt_raw) - len(stmt_raw.lstrip())
                    line_num = self._line_number_at(sanitized_no_pp, stmt_start + leading_ws)
                    self._classify_top_level_statement(stmt, line_num, func_decls, global_vars)
                i += 1
                stmt_start = i
                continue

            i += 1

        return func_defs, func_decls, global_vars

    def _classify_top_level_statement(
        self,
        stmt: str,
        line_num: int,
        func_decls: List[Dict[str, Any]],
        global_vars: List[Dict[str, Any]],
    ) -> None:
        compact = " ".join(stmt.split())
        if not compact:
            return
        if compact.startswith(("typedef ", "struct ", "union ", "enum ")) and "{" in compact:
            # Skip pure type definitions unless declaring a variable after closing brace
            after_brace = compact.rsplit("}", 1)[-1].strip()
            if not after_brace or compact.startswith("typedef "):
                return
        if compact.startswith("typedef "):
            return

        # Function prototype (no '=' and ends with ')')
        if "=" not in compact and compact.endswith(")"):
            m = self._FUNC_HEADER_RE.match(compact)
            if m and m.group("name") not in C_KEYWORDS:
                func_decls.append(
                    {
                        "name": m.group("name"),
                        "return_type": " ".join(m.group("ret").split()),
                        "line": line_num,
                    }
                )
            return

        # Global variable declaration/definition
        # Strip initializer blocks `{...}` so commas inside `{1, 2}` don't split declarators
        stripped_init = self._strip_braces_and_parens(compact)
        is_extern = bool(re.search(r"\bextern\b", stripped_init))
        is_volatile = bool(re.search(r"\bvolatile\b", stripped_init))
        is_static = bool(re.search(r"\bstatic\b", stripped_init))

        # Split comma-separated declarators at top level
        parts = self._split_top_level_commas(compact)
        base_type = ""
        for idx, part in enumerate(parts):
            lhs = part.split("=", 1)[0].strip()
            if not lhs:
                continue
            # Ignore function pointer / prototype-like things with trailing ()
            if "(" in lhs and ")" in lhs and not re.search(r"\(\s*\*\s*[A-Za-z_]", lhs):
                continue

            is_array = "[" in lhs
            lhs_no_arr = re.sub(r"\[[^\]]*\]", "", lhs).strip()

            if idx == 0:
                m = re.match(r"^(.*?)([A-Za-z_][A-Za-z0-9_]*)$", lhs_no_arr)
                if not m:
                    continue
                base_type = m.group(1).strip()
                var_name = m.group(2).strip()
                if not base_type:
                    continue
            else:
                m = re.match(r"^[\*\s]*([A-Za-z_][A-Za-z0-9_]*)$", lhs_no_arr)
                if not m:
                    continue
                var_name = m.group(1).strip()

            if var_name in C_KEYWORDS:
                continue

            global_vars.append(
                {
                    "name": var_name,
                    "type": base_type,
                    "is_extern": is_extern,
                    "is_volatile": is_volatile,
                    "is_static": is_static,
                    "is_array": is_array,
                    "line": line_num,
                }
            )

    @staticmethod
    def _strip_braces_and_parens(text: str) -> str:
        out: List[str] = []
        depth_b = 0
        depth_p = 0
        for ch in text:
            if ch == "{":
                depth_b += 1
            elif ch == "}":
                depth_b = max(0, depth_b - 1)
            elif ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
            elif depth_b == 0 and depth_p == 0:
                out.append(ch)
        return "".join(out)

    @staticmethod
    def _split_top_level_commas(text: str) -> List[str]:
        parts: List[str] = []
        buf: List[str] = []
        depth_b = 0
        depth_p = 0
        depth_s = 0
        for ch in text:
            if ch == "{":
                depth_b += 1
            elif ch == "}":
                depth_b = max(0, depth_b - 1)
            elif ch == "(":
                depth_p += 1
            elif ch == ")":
                depth_p = max(0, depth_p - 1)
            elif ch == "[":
                depth_s += 1
            elif ch == "]":
                depth_s = max(0, depth_s - 1)
            elif ch == "," and depth_b == 0 and depth_p == 0 and depth_s == 0:
                parts.append("".join(buf).strip())
                buf = []
                continue
            buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            parts.append(tail)
        return parts

    @staticmethod
    def _extract_param_names(params_str: str) -> Set[str]:
        names: Set[str] = set()
        if not params_str or params_str.strip() == "void":
            return names
        for part in params_str.split(","):
            part = re.sub(r"\[[^\]]*\]", "", part).strip()
            m = re.search(r"([A-Za-z_][A-Za-z0-9_]*)$", part)
            if m and m.group(1) not in C_KEYWORDS:
                names.add(m.group(1))
        return names

    @staticmethod
    def _classify_var_access_in_line(line: str, var_name: str) -> str:
        """Classify accesses to var_name on a single sanitized C line as read/write/read_write."""
        escaped = re.escape(var_name)
        write_patterns = [
            rf"\b{escaped}(?:\s*\[[^\]]*\])*(?:\s*(?:\.|->)\s*[A-Za-z_][A-Za-z0-9_]*)*\s*(?:<<=|>>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|=(?!=))",
            rf"\b{escaped}(?:\s*\[[^\]]*\])*\s*(?:\+\+|--)",
            rf"(?:\+\+|--)\s*{escaped}\b",
        ]
        compound_patterns = [
            rf"\b{escaped}(?:\s*\[[^\]]*\])*(?:\s*(?:\.|->)\s*[A-Za-z_][A-Za-z0-9_]*)*\s*(?:<<=|>>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=)",
            rf"\b{escaped}(?:\s*\[[^\]]*\])*\s*(?:\+\+|--)",
            rf"(?:\+\+|--)\s*{escaped}\b",
        ]
        is_compound = any(re.search(pat, line) for pat in compound_patterns)
        if is_compound:
            return "read_write"

        is_write = any(re.search(pat, line) for pat in write_patterns)
        if not is_write:
            return "read"

        # Check whether the same line also reads the variable on the RHS (e.g., x = x + 1)
        assign_match = re.search(
            rf"\b{escaped}(?:\s*\[[^\]]*\])*(?:\s*(?:\.|->)\s*[A-Za-z_][A-Za-z0-9_]*)*\s*=(?!=)(.*)",
            line,
        )
        if assign_match and re.search(rf"\b{escaped}\b", assign_match.group(1)):
            return "read_write"
        return "write"

    def analyze_project_dependencies(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Analyze cross-file includes, symbol linkages, call graphs, and race risks."""
        if self._last_analysis is not None and not force_refresh:
            return self._last_analysis

        structure = self.scanner.analyze_project_structure(force_refresh=force_refresh)
        c_files = structure["c_files"]
        h_files = structure["h_files"]
        all_files = h_files + c_files

        rel_h_set: Set[str] = {os.path.relpath(p, self.project_path) for p in h_files}
        basename_to_rel: Dict[str, List[str]] = {}
        for rel in rel_h_set:
            basename_to_rel.setdefault(os.path.basename(rel), []).append(rel)

        include_graph: Dict[str, Dict[str, List[str]]] = {}
        file_dependencies: Dict[str, Set[str]] = {}
        parsed_files: Dict[str, Dict[str, Any]] = {}

        symbol_globals: Dict[str, Dict[str, Any]] = {}
        symbol_functions: Dict[str, Dict[str, Any]] = {}
        extern_references: List[Dict[str, Any]] = []

        # Pass 1: parse includes, top-level globals, and function defs/decls
        for file_path in all_files:
            rel_path = os.path.relpath(file_path, self.project_path)
            raw_code = read_text_file(file_path)

            no_block = re.sub(r"/\*.*?\*/", "", raw_code, flags=re.DOTALL)
            no_comments = re.sub(r"//[^\n]*", "", no_block)
            local_incs = self._LOCAL_INCLUDE_RE.findall(no_comments)
            sys_incs = self._SYSTEM_INCLUDE_RE.findall(no_comments)

            resolved_local: List[str] = []
            unresolved_local: List[str] = []
            for inc in local_incs:
                resolved = self._resolve_local_include(file_path, inc, rel_h_set, basename_to_rel)
                if resolved:
                    if resolved not in resolved_local:
                        resolved_local.append(resolved)
                else:
                    if inc not in unresolved_local:
                        unresolved_local.append(inc)

            include_graph[rel_path] = {
                "local": resolved_local,
                "unresolved_local": unresolved_local,
                "system": sys_incs,
            }
            file_dependencies.setdefault(rel_path, set()).update(resolved_local)

            sanitized = strip_c_comments_and_strings(raw_code)
            sanitized_no_pp = self._remove_preprocessor_lines(sanitized)
            func_defs, func_decls, global_vars = self._parse_top_level_items(sanitized_no_pp)

            parsed_files[rel_path] = {
                "path": file_path,
                "sanitized_no_pp": sanitized_no_pp,
                "func_defs": func_defs,
                "func_decls": func_decls,
                "global_vars": global_vars,
            }

            for fn in func_defs:
                entry = symbol_functions.setdefault(
                    fn["name"],
                    {
                        "name": fn["name"],
                        "return_type": fn["return_type"],
                        "defined_in": rel_path,
                        "line": fn["start_line"],
                        "end_line": fn["end_line"],
                        "is_main": fn["is_main"],
                        "is_isr": fn["is_isr"],
                        "is_static": fn["is_static"],
                        "declared_in": [],
                        "calls": [],
                        "called_from": [],
                    },
                )
                entry["defined_in"] = rel_path
                entry["line"] = fn["start_line"]
                entry["end_line"] = fn["end_line"]
                entry["is_main"] = fn["is_main"]
                entry["is_isr"] = fn["is_isr"]
                entry["is_static"] = fn["is_static"]

            for decl in func_decls:
                entry = symbol_functions.setdefault(
                    decl["name"],
                    {
                        "name": decl["name"],
                        "return_type": decl["return_type"],
                        "defined_in": None,
                        "line": decl["line"],
                        "end_line": decl["line"],
                        "is_main": is_main_function_name(decl["name"]),
                        "is_isr": is_isr_function_name(decl["name"]),
                        "is_static": False,
                        "declared_in": [],
                        "calls": [],
                        "called_from": [],
                    },
                )
                if rel_path not in entry["declared_in"]:
                    entry["declared_in"].append(rel_path)

            for gv in global_vars:
                entry = symbol_globals.setdefault(
                    gv["name"],
                    {
                        "name": gv["name"],
                        "type": gv["type"],
                        "volatile": gv["is_volatile"],
                        "static": gv["is_static"],
                        "is_array": gv["is_array"],
                        "defined_in": None,
                        "line": None,
                        "extern_in": [],
                        "accessed_in": {},
                    },
                )
                if gv["is_volatile"]:
                    entry["volatile"] = True
                if gv["is_array"]:
                    entry["is_array"] = True

                if gv["is_extern"]:
                    if rel_path not in entry["extern_in"]:
                        entry["extern_in"].append(rel_path)
                    extern_references.append(
                        {
                            "variable": gv["name"],
                            "declared_in": rel_path,
                            "line": gv["line"],
                            "defined_in": None,  # Backfilled below
                        }
                    )
                else:
                    if entry["defined_in"] is None:
                        entry["defined_in"] = rel_path
                        entry["line"] = gv["line"]
                        entry["type"] = gv["type"]
                        entry["static"] = gv["is_static"]

        # Backfill extern_references -> defined_in and add file dependencies
        for ref in extern_references:
            gv_info = symbol_globals.get(ref["variable"])
            if gv_info and gv_info["defined_in"]:
                ref["defined_in"] = gv_info["defined_in"]
                if ref["declared_in"] != gv_info["defined_in"]:
                    file_dependencies.setdefault(ref["declared_in"], set()).add(
                        gv_info["defined_in"]
                    )

        # Pass 2: call graph and global variable accesses inside function bodies
        call_graph: List[Dict[str, Any]] = []
        cross_file_calls: List[Dict[str, Any]] = []
        adj_calls: Dict[str, Set[str]] = {}

        for rel_path, pdata in parsed_files.items():
            sanitized = pdata["sanitized_no_pp"]
            for fn in pdata["func_defs"]:
                caller = fn["name"]
                body = sanitized[fn["body_start"] : fn["body_end"]]
                body_base_line = self._line_number_at(sanitized, fn["body_start"])

                # 2a. Function calls
                seen_callees: Set[Tuple[str, int]] = set()
                for m in self._CALL_RE.finditer(body):
                    callee = m.group(1)
                    if callee in C_KEYWORDS or callee == caller:
                        continue
                    call_line = body_base_line + body.count("\n", 0, m.start())
                    if (callee, call_line) in seen_callees:
                        continue
                    seen_callees.add((callee, call_line))

                    if callee in symbol_functions:
                        callee_file = symbol_functions[callee].get("defined_in")
                        is_cross = bool(callee_file and callee_file != rel_path)
                        edge = {
                            "caller_func": caller,
                            "caller_file": rel_path,
                            "callee_func": callee,
                            "callee_file": callee_file,
                            "line": call_line,
                            "is_cross_file": is_cross,
                        }
                        call_graph.append(edge)
                        adj_calls.setdefault(caller, set()).add(callee)
                        if callee not in symbol_functions[caller]["calls"]:
                            symbol_functions[caller]["calls"].append(callee)
                        if caller not in symbol_functions[callee]["called_from"]:
                            symbol_functions[callee]["called_from"].append(caller)
                        if is_cross and callee_file:
                            cross_file_calls.append(edge)
                            file_dependencies.setdefault(rel_path, set()).add(callee_file)

                # 2b. Global variable accesses
                param_names = self._extract_param_names(fn["params"])
                body_lines = body.splitlines()
                for offset, bline in enumerate(body_lines):
                    if not bline.strip():
                        continue
                    line_num = body_base_line + offset
                    for var_name, gv_info in symbol_globals.items():
                        if var_name in param_names:
                            continue
                        # Static globals are only visible in their defining file
                        if gv_info["static"] and gv_info["defined_in"] and gv_info["defined_in"] != rel_path:
                            continue
                        if not re.search(rf"\b{re.escape(var_name)}\b", bline):
                            continue
                        access_type = self._classify_var_access_in_line(bline, var_name)
                        file_acc = gv_info["accessed_in"].setdefault(
                            rel_path, {"reads": [], "writes": [], "functions": []}
                        )
                        if caller not in file_acc["functions"]:
                            file_acc["functions"].append(caller)
                        if access_type in ("read", "read_write"):
                            file_acc["reads"].append({"function": caller, "line": line_num})
                        if access_type in ("write", "read_write"):
                            file_acc["writes"].append({"function": caller, "line": line_num})

                        # Accessing a global defined in another file creates a file dependency
                        if gv_info["defined_in"] and gv_info["defined_in"] != rel_path:
                            file_dependencies.setdefault(rel_path, set()).add(gv_info["defined_in"])

        # Pass 3: compute transitive main-reachable and ISR-reachable functions
        main_reachable: Set[str] = set()
        isr_origins: Dict[str, Set[str]] = {}

        def _bfs(start_fn: str) -> Set[str]:
            visited: Set[str] = {start_fn}
            queue: deque[str] = deque([start_fn])
            while queue:
                cur = queue.popleft()
                for nxt in adj_calls.get(cur, set()):
                    if nxt not in visited:
                        visited.add(nxt)
                        queue.append(nxt)
            return visited

        for fname, finfo in symbol_functions.items():
            if finfo.get("defined_in") is None:
                continue
            if finfo.get("is_main"):
                main_reachable.update(_bfs(fname))
            if finfo.get("is_isr"):
                for reached in _bfs(fname):
                    isr_origins.setdefault(reached, set()).add(fname)

        # Pass 4: assess cross-file race risks for global variables
        cross_file_race_risks: List[Dict[str, Any]] = []
        for var_name, gv_info in symbol_globals.items():
            accessed_files = sorted(gv_info["accessed_in"].keys())
            if not accessed_files:
                continue

            main_accesses: List[Dict[str, Any]] = []
            isr_accesses: List[Dict[str, Any]] = []
            distinct_isrs: Set[str] = set()
            read_count = 0
            write_count = 0

            for rel_f, acc in gv_info["accessed_in"].items():
                for r in acc["reads"]:
                    read_count += 1
                    fn_name = r["function"]
                    if fn_name in main_reachable:
                        main_accesses.append({"file": rel_f, "function": fn_name, "line": r["line"], "op": "read"})
                    if fn_name in isr_origins:
                        distinct_isrs.update(isr_origins[fn_name])
                        isr_accesses.append({"file": rel_f, "function": fn_name, "line": r["line"], "op": "read"})
                for w in acc["writes"]:
                    write_count += 1
                    fn_name = w["function"]
                    if fn_name in main_reachable:
                        main_accesses.append({"file": rel_f, "function": fn_name, "line": w["line"], "op": "write"})
                    if fn_name in isr_origins:
                        distinct_isrs.update(isr_origins[fn_name])
                        isr_accesses.append({"file": rel_f, "function": fn_name, "line": w["line"], "op": "write"})

            multi_file = len(accessed_files) >= 2 or (
                gv_info["defined_in"] is not None
                and any(f != gv_info["defined_in"] for f in accessed_files)
            ) or len(gv_info["extern_in"]) > 0

            has_main = len(main_accesses) > 0
            has_isr = len(isr_accesses) > 0
            has_write = write_count > 0
            has_isr_write = any(a["op"] == "write" for a in isr_accesses)
            has_main_write = any(a["op"] == "write" for a in main_accesses)
            multi_isr = len(distinct_isrs) >= 2

            risk_level: Optional[str] = None
            reasons: List[str] = []

            if has_write and ((has_main and has_isr) or multi_isr):
                if multi_file or has_isr_write or has_main_write:
                    risk_level = "HIGH"
                    if has_main and has_isr:
                        reasons.append(
                            f"accessed in both main context ({len(main_accesses)} ops) and ISR context ({len(isr_accesses)} ops)"
                        )
                    if multi_isr:
                        reasons.append(f"shared across multiple ISRs ({', '.join(sorted(distinct_isrs))})")
                    if len(accessed_files) >= 2:
                        reasons.append(f"spans {len(accessed_files)} files ({', '.join(accessed_files)})")
            elif multi_file and has_write:
                risk_level = "MEDIUM"
                reasons.append(
                    f"written across multiple files ({', '.join(accessed_files)}; {read_count} reads, {write_count} writes)"
                )
            elif multi_file and read_count > 0:
                risk_level = "LOW"
                reasons.append(
                    f"shared across files ({', '.join(accessed_files)}) with read-only accesses ({read_count} reads)"
                )

            if risk_level:
                cross_file_race_risks.append(
                    {
                        "variable": var_name,
                        "risk_level": risk_level,
                        "description": "; ".join(reasons),
                        "defined_in": gv_info["defined_in"],
                        "extern_in": gv_info["extern_in"],
                        "accessed_files": accessed_files,
                        "main_accesses": main_accesses,
                        "isr_accesses": isr_accesses,
                        "read_count": read_count,
                        "write_count": write_count,
                    }
                )

        rank = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
        cross_file_race_risks.sort(key=lambda r: (rank.get(r["risk_level"], 9), r["variable"]))

        # Only count defined functions (or all known functions) cleanly
        defined_functions = {
            name: info for name, info in symbol_functions.items() if info.get("defined_in") is not None
        }

        analysis: Dict[str, Any] = {
            "project_path": self.project_path,
            "include_graph": include_graph,
            "file_dependencies": {k: sorted(v) for k, v in sorted(file_dependencies.items())},
            "extern_references": extern_references,
            "call_graph": call_graph,
            "cross_file_calls": cross_file_calls,
            "symbol_table": {
                "globals": symbol_globals,
                "functions": defined_functions,
                "declared_only_functions": sorted(
                    name for name, info in symbol_functions.items() if info.get("defined_in") is None
                ),
            },
            "cross_file_race_risks": cross_file_race_risks,
            "summary": {
                "total_files": len(all_files),
                "total_globals": len(symbol_globals),
                "total_functions": len(defined_functions),
                "total_cross_file_calls": len(cross_file_calls),
                "total_extern_references": len(extern_references),
                "high_risk_count": sum(1 for r in cross_file_race_risks if r["risk_level"] == "HIGH"),
                "medium_risk_count": sum(1 for r in cross_file_race_risks if r["risk_level"] == "MEDIUM"),
                "low_risk_count": sum(1 for r in cross_file_race_risks if r["risk_level"] == "LOW"),
            },
        }
        self._last_analysis = analysis
        return analysis

    def get_dependency_report(self) -> str:
        """Render the cross-file dependency and race risk analysis as Markdown."""
        analysis = self._last_analysis or self.analyze_project_dependencies()
        summary = analysis["summary"]

        lines: List[str] = [
            "# Cross-File Dependency Report",
            "",
            f"- **Project Path**: `{analysis['project_path']}`",
            f"- **Scanned C/H Files**: {summary['total_files']}",
            f"- **Global Variables**: {summary['total_globals']}",
            f"- **Defined Functions**: {summary['total_functions']}",
            f"- **Cross-File Function Calls**: {summary['total_cross_file_calls']}",
            f"- **Extern Variable References**: {summary['total_extern_references']}",
            f"- **Cross-File Race Risks**: {len(analysis['cross_file_race_risks'])} "
            f"(HIGH: {summary['high_risk_count']}, MEDIUM: {summary['medium_risk_count']}, LOW: {summary['low_risk_count']})",
            "",
            "## File Dependencies",
        ]

        for rel_file, deps in analysis["file_dependencies"].items():
            dep_str = ", ".join(f"`{d}`" for d in deps) if deps else "_none_"
            lines.append(f"- `{rel_file}` -> {dep_str}")

        lines.extend(["", "## Cross-File Function Calls"])
        if analysis["cross_file_calls"]:
            for edge in analysis["cross_file_calls"]:
                lines.append(
                    f"- `{edge['caller_file']}:{edge['line']}` `{edge['caller_func']}()` "
                    f"-> `{edge['callee_file']}` `{edge['callee_func']}()`"
                )
        else:
            lines.append("- _No cross-file function calls detected._")

        lines.extend(["", "## Shared Global Variables & Extern Linkages"])
        if analysis["symbol_table"]["globals"]:
            for var_name, gv in sorted(analysis["symbol_table"]["globals"].items()):
                def_loc = f"`{gv['defined_in']}:{gv['line']}`" if gv["defined_in"] else "_external_"
                externs = ", ".join(f"`{e}`" for e in gv["extern_in"]) if gv["extern_in"] else "_none_"
                acc_files = ", ".join(f"`{f}`" for f in sorted(gv["accessed_in"].keys())) or "_none_"
                lines.append(
                    f"- **`{var_name}`** (`{gv['type']}`): defined in {def_loc}; "
                    f"extern in {externs}; accessed in {acc_files}"
                )
        else:
            lines.append("- _No global variables detected._")

        lines.extend(["", "## Potential Cross-File Race Risks"])
        if analysis["cross_file_race_risks"]:
            for risk in analysis["cross_file_race_risks"]:
                lines.append(
                    f"- **{risk['variable']}** (`{risk['risk_level']}`): {risk['description']}"
                )
        else:
            lines.append("- _No cross-file race risks detected._")

        lines.append("")
        return "\n".join(lines)
