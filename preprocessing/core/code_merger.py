"""Multi-file C/H code merger supporting smart, full, summary, and main_only strategies."""

from __future__ import annotations

import os
import re
from collections import deque
from typing import Any, Dict, List, Optional, Set, Tuple

from preprocessing.analyzers.cross_file_analyzer import CrossFileAnalyzer
from preprocessing.core.project_scanner import (
    ProjectScanner,
    is_isr_function_name,
    is_main_function_name,
    read_text_file,
    strip_c_comments_and_strings,
)


VALID_MERGE_STRATEGIES = ("smart", "full", "summary", "main_only")


class CodeMerger:
    """Merge multi-file C/H projects into a unified C source unit under line budgets."""

    _LOCAL_INCLUDE_LINE_RE = re.compile(r'^\s*#\s*include\s*"([^"]+)"\s*$')
    _SYSTEM_INCLUDE_LINE_RE = re.compile(r"^\s*#\s*include\s*<([^>]+)>\s*$")

    def __init__(self, max_total_lines: int = 10000):
        if max_total_lines <= 0:
            raise ValueError("max_total_lines must be a positive integer")
        self.max_total_lines = int(max_total_lines)

    @staticmethod
    def _is_comment_or_blank_line(line: str, in_block_comment: bool) -> Tuple[bool, bool]:
        """Return (should_drop, new_in_block_comment) for compacting blank/comment-only lines."""
        stripped = line.strip()
        if in_block_comment:
            if "*/" in stripped:
                after = stripped.split("*/", 1)[1].strip()
                return (not bool(after), False)
            return (True, True)
        if not stripped:
            return (True, False)
        if stripped.startswith("//"):
            return (True, False)
        if stripped.startswith("/*"):
            if "*/" in stripped[2:]:
                after = stripped[2:].split("*/", 1)[1].strip()
                return (not bool(after), False)
            return (True, True)
        return (False, False)

    @classmethod
    def _compact_lines(cls, numbered_lines: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
        """Drop blank and pure-comment lines while retaining original 1-based line numbers."""
        result: List[Tuple[int, str]] = []
        in_block = False
        for orig_ln, line in numbered_lines:
            drop, in_block = cls._is_comment_or_blank_line(line, in_block)
            if not drop:
                result.append((orig_ln, line))
        return result

    @staticmethod
    def _topological_sort_headers(
        selected_headers: List[str], include_graph: Dict[str, Dict[str, List[str]]]
    ) -> List[str]:
        """Order headers so included headers appear before headers that include them."""
        header_set = set(selected_headers)
        in_degree: Dict[str, int] = {h: 0 for h in selected_headers}
        dependents: Dict[str, List[str]] = {h: [] for h in selected_headers}

        for h in selected_headers:
            for dep in include_graph.get(h, {}).get("local", []):
                if dep in header_set and dep != h:
                    dependents[dep].append(h)
                    in_degree[h] += 1

        queue: deque[str] = deque(sorted(h for h, deg in in_degree.items() if deg == 0))
        ordered: List[str] = []

        while queue:
            cur = queue.popleft()
            ordered.append(cur)
            for nxt in sorted(dependents[cur]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        # Break any include cycle deterministically
        if len(ordered) < len(selected_headers):
            remaining = sorted(h for h in selected_headers if h not in ordered)
            ordered.extend(remaining)
        return ordered

    @staticmethod
    def _collect_transitive_headers(
        seed_files: List[str],
        all_headers: Set[str],
        include_graph: Dict[str, Dict[str, List[str]]],
    ) -> List[str]:
        """Collect all project headers transitively included by seed_files."""
        needed: Set[str] = set()
        queue: deque[str] = deque(seed_files)
        visited: Set[str] = set(seed_files)
        while queue:
            cur = queue.popleft()
            for inc in include_graph.get(cur, {}).get("local", []):
                if inc in all_headers:
                    needed.add(inc)
                    if inc not in visited:
                        visited.add(inc)
                        queue.append(inc)
        return sorted(needed)

    def _preprocess_file_lines(
        self,
        rel_path: str,
        abs_path: str,
        merged_headers: Set[str],
        project_path: str,
        rel_h_set: Set[str],
        basename_to_rel: Dict[str, List[str]],
        collected_sys_includes: List[str],
        compact: bool = False,
        summarize_funcs: Optional[Dict[str, Any]] = None,
    ) -> List[Tuple[int, str]]:
        """
        Read a file and return [(orig_line_num, transformed_line), ...].
        Hoists system includes, neutralizes already-merged local includes, and
        optionally compacts comments or summarizes non-critical helper functions.
        """
        raw = read_text_file(abs_path)
        raw_lines = raw.splitlines()

        # Optional summary mode: collapse non-critical function bodies in .c files
        skip_ranges: List[Tuple[int, int, str]] = []
        if summarize_funcs and rel_path.endswith(".c"):
            keep_funcs: Set[str] = summarize_funcs["keep_funcs"]
            file_funcs: List[Dict[str, Any]] = summarize_funcs["file_funcs"]
            for fn in file_funcs:
                if fn["name"] not in keep_funcs and fn["end_line"] > fn["start_line"]:
                    omitted = fn["end_line"] - fn["start_line"] + 1
                    signature = f"{fn['return_type']} {fn['name']}({fn['params']}); /* [SUMMARIZED] {omitted} lines omitted */"
                    skip_ranges.append((fn["start_line"], fn["end_line"], signature))
            skip_ranges.sort(key=lambda r: r[0])

        transformed: List[Tuple[int, str]] = []
        skip_idx = 0
        line_idx = 0
        total = len(raw_lines)
        base_dir = os.path.dirname(abs_path)

        while line_idx < total:
            orig_ln = line_idx + 1

            # Check if this line starts a summarized function
            if skip_idx < len(skip_ranges) and orig_ln == skip_ranges[skip_idx][0]:
                start_ln, end_ln, sig = skip_ranges[skip_idx]
                transformed.append((start_ln, sig))
                line_idx = end_ln  # jump past end_ln (1-based -> next 0-based index)
                skip_idx += 1
                continue

            line = raw_lines[line_idx]

            # Hoist system includes
            sys_m = self._SYSTEM_INCLUDE_LINE_RE.match(line)
            if sys_m:
                inc_hdr = sys_m.group(1).strip()
                if inc_hdr not in collected_sys_includes:
                    collected_sys_includes.append(inc_hdr)
                line_idx += 1
                continue

            # Handle local includes
            loc_m = self._LOCAL_INCLUDE_LINE_RE.match(line)
            if loc_m:
                inc_target = loc_m.group(1).strip()
                resolved = self._resolve_include_rel(
                    base_dir, project_path, inc_target, rel_h_set, basename_to_rel
                )
                if resolved and resolved in merged_headers:
                    if not compact:
                        transformed.append(
                            (orig_ln, f'/* [CLOVER_MERGED_INCLUDE] #include "{inc_target}" */')
                        )
                    line_idx += 1
                    continue

            transformed.append((orig_ln, line))
            line_idx += 1

        if compact:
            transformed = self._compact_lines(transformed)

        return transformed

    @staticmethod
    def _resolve_include_rel(
        base_dir: str,
        project_path: str,
        inc_target: str,
        rel_h_set: Set[str],
        basename_to_rel: Dict[str, List[str]],
    ) -> Optional[str]:
        candidates = [
            os.path.normpath(os.path.join(base_dir, inc_target)),
            os.path.normpath(os.path.join(project_path, inc_target)),
        ]
        for cand in candidates:
            if os.path.isfile(cand):
                rel = os.path.relpath(cand, project_path)
                if not rel.startswith(".."):
                    return rel
        norm = os.path.normpath(inc_target)
        if norm in rel_h_set:
            return norm
        matches = basename_to_rel.get(os.path.basename(inc_target), [])
        if len(matches) == 1:
            return matches[0]
        return None

    def _select_and_order_files(
        self,
        strategy: str,
        project_path: str,
        structure: Dict[str, Any],
        dep_analysis: Dict[str, Any],
    ) -> Tuple[List[str], List[str], List[str], Dict[str, Set[str]]]:
        """
        Determine (ordered_headers, ordered_c_files, excluded_files, summary_keep_funcs_by_file).
        All returned file lists use relative paths within project_path.
        """
        all_h = [os.path.relpath(p, project_path) for p in structure["h_files"]]
        all_c = [os.path.relpath(p, project_path) for p in structure["c_files"]]
        all_h_set = set(all_h)
        include_graph = dep_analysis["include_graph"]

        main_rel = {os.path.relpath(p, project_path) for p in structure["main_files"]}
        isr_rel = {os.path.relpath(p, project_path) for p in structure["isr_files"]}

        # Identify files participating in race risks, shared globals, and main/ISR call graphs
        risk_files: Set[str] = set()
        high_risk_files: Set[str] = set()
        for risk in dep_analysis["cross_file_race_risks"]:
            files_for_risk = set(risk.get("accessed_files", []))
            if risk.get("defined_in"):
                files_for_risk.add(risk["defined_in"])
            risk_files.update(files_for_risk)
            if risk.get("risk_level") == "HIGH":
                high_risk_files.update(files_for_risk)

        # Call-graph reachability from main and ISR functions
        funcs = dep_analysis["symbol_table"]["functions"]
        globals_tbl = dep_analysis["symbol_table"]["globals"]
        adj: Dict[str, Set[str]] = {}
        for edge in dep_analysis["call_graph"]:
            adj.setdefault(edge["caller_func"], set()).add(edge["callee_func"])

        reachable_funcs: Set[str] = set()
        queue: deque[str] = deque(
            fn for fn, info in funcs.items() if info.get("is_main") or info.get("is_isr")
        )
        while queue:
            cur = queue.popleft()
            if cur in reachable_funcs:
                continue
            reachable_funcs.add(cur)
            for nxt in adj.get(cur, set()):
                if nxt not in reachable_funcs:
                    queue.append(nxt)

        reachable_c_files: Set[str] = {
            funcs[fn]["defined_in"]
            for fn in reachable_funcs
            if fn in funcs and funcs[fn].get("defined_in") in all_c
        }

        # Functions that directly access any global variable
        global_touching_funcs: Set[str] = set()
        for gv in globals_tbl.values():
            for acc in gv.get("accessed_in", {}).values():
                global_touching_funcs.update(acc.get("functions", []))

        def c_priority_key(rel_c: str) -> Tuple[int, str]:
            if rel_c in main_rel:
                return (0, rel_c)
            if rel_c in isr_rel:
                return (1, rel_c)
            if rel_c in high_risk_files:
                return (2, rel_c)
            if rel_c in risk_files:
                return (3, rel_c)
            if rel_c in reachable_c_files:
                return (4, rel_c)
            return (5, rel_c)

        summary_keep_funcs: Dict[str, Set[str]] = {}
        for fn, info in funcs.items():
            f_rel = info.get("defined_in")
            if not f_rel:
                continue
            if info.get("is_main") or info.get("is_isr") or fn in global_touching_funcs:
                summary_keep_funcs.setdefault(f_rel, set()).add(fn)

        if strategy == "full":
            selected_c = sorted(all_c, key=c_priority_key)
            selected_h = self._topological_sort_headers(all_h, include_graph)
        elif strategy == "main_only":
            if main_rel:
                selected_c = sorted(main_rel)
            elif all_c:
                # Fallback: pick largest C file
                largest_c = max(all_c, key=lambda r: structure["file_details"][r]["size"])
                selected_c = [largest_c]
            else:
                selected_c = []
            needed_h = self._collect_transitive_headers(selected_c, all_h_set, include_graph)
            selected_h = self._topological_sort_headers(needed_h, include_graph)
        elif strategy == "smart":
            relevant_c = (main_rel | isr_rel | risk_files | reachable_c_files) & set(all_c)
            if not relevant_c:
                relevant_c = set(all_c)
            selected_c = sorted(relevant_c, key=c_priority_key)
            needed_h = self._collect_transitive_headers(selected_c, all_h_set, include_graph)
            selected_h = self._topological_sort_headers(needed_h, include_graph)
        elif strategy == "summary":
            relevant_c = (main_rel | isr_rel | risk_files | reachable_c_files) & set(all_c)
            if not relevant_c:
                relevant_c = set(all_c)
            selected_c = sorted(relevant_c, key=c_priority_key)
            needed_h = self._collect_transitive_headers(selected_c, all_h_set, include_graph)
            selected_h = self._topological_sort_headers(needed_h, include_graph)
        else:
            raise ValueError(
                f"Unsupported merge strategy '{strategy}'. Expected one of {VALID_MERGE_STRATEGIES}"
            )

        selected_set = set(selected_h) | set(selected_c)
        excluded = sorted(f for f in (all_h + all_c) if f not in selected_set)
        return selected_h, selected_c, excluded, summary_keep_funcs

    def merge_project_code(
        self,
        project_path: str,
        strategy: str = "smart",
        max_total_lines: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Merge project C/H files according to strategy and max_total_lines budget."""
        if strategy not in VALID_MERGE_STRATEGIES:
            raise ValueError(
                f"Unsupported merge strategy '{strategy}'. Expected one of {VALID_MERGE_STRATEGIES}"
            )

        effective_max = int(max_total_lines) if max_total_lines is not None else self.max_total_lines
        if effective_max <= 0:
            raise ValueError("max_total_lines must be a positive integer")

        abs_project = os.path.abspath(project_path)
        scanner = ProjectScanner(abs_project)
        structure = scanner.analyze_project_structure()
        analyzer = CrossFileAnalyzer(abs_project)
        dep_analysis = analyzer.analyze_project_dependencies()

        selected_h, selected_c, excluded_by_strategy, summary_keep_funcs = (
            self._select_and_order_files(strategy, abs_project, structure, dep_analysis)
        )

        all_h_rel = {os.path.relpath(p, abs_project) for p in structure["h_files"]}
        basename_to_rel: Dict[str, List[str]] = {}
        for rel in all_h_rel:
            basename_to_rel.setdefault(os.path.basename(rel), []).append(rel)

        merged_h_set = set(selected_h)
        ordered_files = selected_h + selected_c

        # Parse function spans for summary mode if needed
        parsed_funcs_by_file: Dict[str, List[Dict[str, Any]]] = {}
        if strategy == "summary":
            for rel_c in selected_c:
                abs_c = os.path.join(abs_project, rel_c)
                raw = read_text_file(abs_c)
                san = strip_c_comments_and_strings(raw)
                san_no_pp = analyzer._remove_preprocessor_lines(san)
                fdefs, _, _ = analyzer._parse_top_level_items(san_no_pp)
                parsed_funcs_by_file[rel_c] = fdefs

        def build_file_blocks(compact: bool) -> Tuple[List[str], List[Tuple[str, List[Tuple[int, str]]]]]:
            sys_includes: List[str] = []
            blocks: List[Tuple[str, List[Tuple[int, str]]]] = []
            for rel_file in ordered_files:
                abs_file = os.path.join(abs_project, rel_file)
                summarize_cfg = None
                if strategy == "summary" and rel_file.endswith(".c"):
                    summarize_cfg = {
                        "keep_funcs": summary_keep_funcs.get(rel_file, set()),
                        "file_funcs": parsed_funcs_by_file.get(rel_file, []),
                    }
                file_lines = self._preprocess_file_lines(
                    rel_path=rel_file,
                    abs_path=abs_file,
                    merged_headers=merged_h_set,
                    project_path=abs_project,
                    rel_h_set=all_h_rel,
                    basename_to_rel=basename_to_rel,
                    collected_sys_includes=sys_includes,
                    compact=compact,
                    summarize_funcs=summarize_cfg,
                )
                blocks.append((rel_file, file_lines))
            return sys_includes, blocks

        # Summary always compacts; smart compacts automatically if raw exceeds budget
        initial_compact = strategy == "summary"
        sys_includes, blocks = build_file_blocks(compact=initial_compact)

        def estimate_total(sys_incs: List[str], file_blocks: List[Tuple[str, List[Tuple[int, str]]]]) -> int:
            # 1 banner line + sys includes + per-file marker + file lines
            return 1 + len(sys_incs) + sum(1 + len(flines) for _, flines in file_blocks)

        if strategy == "smart" and estimate_total(sys_includes, blocks) > effective_max:
            sys_includes, blocks = build_file_blocks(compact=True)

        # Assemble final merged output strictly within effective_max
        merged_lines: List[str] = []
        line_map: List[Dict[str, Any]] = []
        included_files: List[str] = []
        excluded_files: List[str] = list(excluded_by_strategy)
        truncated = False

        # Header comment (only if budget allows more than just raw code)
        if effective_max >= 5:
            merged_lines.append(
                f"/* Clover Merged Project | strategy={strategy} | max_total_lines={effective_max} */"
            )

        for inc in sys_includes:
            if len(merged_lines) >= effective_max:
                truncated = True
                break
            merged_lines.append(f"#include <{inc}>")

        for block_idx, (rel_file, numbered_lines) in enumerate(blocks):
            remaining = effective_max - len(merged_lines)
            if remaining <= 0:
                truncated = True
                if rel_file not in excluded_files:
                    excluded_files.append(rel_file)
                continue

            marker = f"/* === FILE: {rel_file} === */"
            needed_for_file = 1 + len(numbered_lines)

            if needed_for_file <= remaining:
                merged_lines.append(marker)
                seg_start = len(merged_lines) + 1
                orig_lines_recorded: List[int] = []
                for orig_ln, text in numbered_lines:
                    merged_lines.append(text)
                    orig_lines_recorded.append(orig_ln)
                seg_end = len(merged_lines)
                included_files.append(rel_file)
                if orig_lines_recorded:
                    line_map.append(
                        {
                            "file": rel_file,
                            "merged_start": seg_start,
                            "merged_end": seg_end,
                            "orig_start": orig_lines_recorded[0],
                            "orig_end": orig_lines_recorded[-1],
                            "orig_lines": orig_lines_recorded,
                        }
                    )
            else:
                # Tight budget: reserve 1 line for truncation marker if possible
                truncated = True
                reserve = 1 if remaining >= 2 else 0
                usable = remaining - reserve

                # Only include a partial file if we have room for marker + >=1 code line
                if usable >= 2:
                    merged_lines.append(marker)
                    usable -= 1
                    seg_start = len(merged_lines) + 1
                    orig_lines_recorded = []
                    for orig_ln, text in numbered_lines[:usable]:
                        merged_lines.append(text)
                        orig_lines_recorded.append(orig_ln)
                    seg_end = len(merged_lines)
                    included_files.append(rel_file)
                    if orig_lines_recorded:
                        line_map.append(
                            {
                                "file": rel_file,
                                "merged_start": seg_start,
                                "merged_end": seg_end,
                                "orig_start": orig_lines_recorded[0],
                                "orig_end": orig_lines_recorded[-1],
                                "orig_lines": orig_lines_recorded,
                            }
                        )
                else:
                    if rel_file not in excluded_files:
                        excluded_files.append(rel_file)

                # Mark remaining files as excluded due to line limit
                for rem_file, _ in blocks[block_idx + 1 :]:
                    if rem_file not in excluded_files:
                        excluded_files.append(rem_file)

                if len(merged_lines) < effective_max:
                    merged_lines.append(
                        f"/* [CLOVER_TRUNCATED] Reached max_total_lines={effective_max} */"
                    )
                break

        # Final hard guarantee on line budget
        if len(merged_lines) > effective_max:
            merged_lines = merged_lines[:effective_max]
            truncated = True

        merged_code = "\n".join(merged_lines)
        return {
            "code": merged_code,
            "strategy": strategy,
            "total_lines": len(merged_lines),
            "original_total_lines": structure["total_lines"],
            "max_total_lines": effective_max,
            "truncated": truncated,
            "files_included": len(included_files),
            "included_files": included_files,
            "excluded_files": sorted(set(excluded_files)),
            "line_map": line_map,
        }

    @staticmethod
    def map_merged_line(line_map: List[Dict[str, Any]], merged_line: int) -> Optional[Dict[str, Any]]:
        """Map a 1-based line number in merged C code back to its original file and line."""
        for seg in line_map:
            if seg["merged_start"] <= merged_line <= seg["merged_end"]:
                offset = merged_line - seg["merged_start"]
                orig_lines = seg.get("orig_lines")
                if orig_lines and offset < len(orig_lines):
                    orig_line = orig_lines[offset]
                else:
                    orig_line = seg["orig_start"] + offset
                return {"file": seg["file"], "line": orig_line}
        return None
