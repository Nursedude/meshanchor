#!/usr/bin/env python3
"""
MeshAnchor Linter - Check for common issues and coding standards.

Checks:
- MF001: Path.home() violations (must use get_real_user_home for sudo compatibility)
- MF002: shell=True in subprocess calls (security risk)
- MF003: Bare except: clauses (should use except Exception:)
- MF004: Missing timeout in subprocess calls
- MF005: (removed — was GLib.idle_add check, GTK4 removed in v0.5.x)
- MF006: safe_import for first-party modules (must use direct imports)
- MF007: Direct TCPInterface creation (must use connection manager, Issue #17)
- MF008: Raw systemctl for service state decisions (must use service_check, Issue #20)
- MF009: RNS.Reticulum() without configdir (causes EADDRINUSE, Issue #12)
- MF010: time.sleep() in daemon loops (must use _stop_event.wait(), H1)
- MF011: Repair logic in _nomadnet_rns_checks.py (must be in _rns_repair.py/diagnostics)
- MF012: Context-loaded doc size (persistent_issues.md must stay under 40k chars)
- MF013: Bare sqlite3.connect() outside db_helpers.py (must use connect_tuned)
- MF014: Direct MeshCore.create_serial / create_tcp / serial.Serial outside meshcore_connection.py
- MF016: @patch('src.utils.paths.…') in tests — production imports via bare 'utils.paths', divergent class objects
- MA017: hardened systemd unit (ProtectHome=read-only) ReadWritePaths drift vs the three meshanchor buckets (Issue #58 class, ported from MeshForge MF017)
- MF019: RNS.Reticulum() outside the guarded chokepoint (must use open_reticulum from utils.rns_init; #68/#69, ported from MeshForge 2026-05-31)
- MF020: apply_config_and_restart() return (bool, msg) discarded in TUI handlers (hardcoded-success-after-unchecked-action, honest-signal #74-#77; ported from MeshForge 2026-06-08)
- MF023: blocking meshtastic interface creation (_create_interface — the nodedb sync) in the map collector outside the bounded helper _collect_interface_bounded (serving must never block on collection; ported from MeshForge 2026-06-23)
- MF024: version SSOT vs pyproject/README badge+heading drift (delegates to scripts/version_consistency_check.py; ported from MeshForge 2026-07-07)
- MA022: bare/exit-code-masked pip & swallowed apt in shell installers (must route through scripts/lib/install_common.sh — pip-presence + PEP 668 + checked rc; install-hardening arc, ported from MeshForge MF022)
- MF025: file-size ratchet — src/ python files over 1,500 lines (frozen 2026-07-13 baseline for the 2 known offenders, which may only shrink; split the file, never raise the cap; ported from MeshForge MF025)
- MF026: config/state torn-write guard — os.O_TRUNC banned + non-atomic config `open("w")` ratcheted vs a frozen baseline (route through utils.paths.atomic_write_text; ported from MeshForge MF026)
- MF027: health-check fail-dark guard — check_* except-handler returning HealthResult(healthy=True) with no reason, or None (MA shape of MeshForge MF027; healthy-with-reason convention; build:fix doctrine 2026-07-29)
- MF031: exact map position (5+ decimals of a degree) in a tracked file, .claude/ included (scripts/position_check.py, byte-locked in both apps; also run on every branch by private_details.yml)

Usage:
    python3 scripts/lint.py [files...]
    python3 scripts/lint.py --all
    python3 scripts/lint.py --staged
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple, Optional
from dataclasses import dataclass
from enum import Enum


class Severity(Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass
class LintIssue:
    file: str
    line: int
    severity: Severity
    code: str
    message: str

    def __str__(self):
        icon = {"error": "E", "warning": "W", "info": "I"}[self.severity.value]
        return f"{self.file}:{self.line}: [{icon}] {self.code}: {self.message}"


class MeshAnchorLinter:
    """Linter for MeshAnchor-specific coding standards."""

    def __init__(self):
        self.issues: List[LintIssue] = []

    def lint_file(self, filepath: str) -> List[LintIssue]:
        """Lint a single file and return issues found."""
        issues = []

        if not filepath.endswith('.py'):
            return issues

        # Self-skip: the linter source legitimately contains every pattern
        # it detects (in detection regexes, docstrings, allowlist comments).
        if os.path.basename(filepath) == 'lint.py' and 'scripts' in filepath.split(os.sep):
            return issues

        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                lines = f.readlines()
        except (IOError, OSError) as e:
            return [LintIssue(filepath, 0, Severity.ERROR, "MF000", f"Cannot read file: {e}")]

        content = ''.join(lines)

        # Check each line. Track the running char offset so the lookahead/
        # lookback rules use THIS line's position, not content.find(line) —
        # which returns the FIRST textual occurrence, silently misclassifying
        # a real violation on a later duplicate line (2026-07-09 frontier
        # review of the gates, ported from MeshForge).
        offset = 0
        for i, line in enumerate(lines, 1):
            issues.extend(self._check_line(filepath, i, line, content, offset))
            offset += len(line)

        return issues

    def _check_line(self, filepath: str, lineno: int, line: str, content: str,
                    line_offset: int = -1) -> List[LintIssue]:
        """Check a single line for issues."""
        issues = []
        stripped = line.strip()
        if line_offset < 0:
            line_offset = content.find(line)

        # Skip comments
        if stripped.startswith('#'):
            return issues

        # MF001: Path.home() violation
        # Skip the paths.py utility file that defines get_real_user_home()
        if 'Path.home()' in line and 'paths.py' not in filepath:
            # Skip string literals (changelog entries, documentation,
            # error messages — including f-strings and r-strings that the
            # lint rule formerly missed).
            is_string_literal = (
                stripped.startswith('"') or stripped.startswith("'")
                or stripped.startswith('f"') or stripped.startswith("f'")
                or stripped.startswith('rf"') or stripped.startswith("rf'")
                or stripped.startswith('fr"') or stripped.startswith("fr'")
                or stripped.startswith('r"') or stripped.startswith("r'")
            )
            # Acceptable fallback patterns:
            # 1. return Path.home() in a fallback function
            # 2. else Path.home() in a ternary after SUDO_USER check
            # 3. Inside an except ImportError block with SUDO_USER handling nearby
            is_fallback_pattern = (
                'return Path.home()' in line or
                'else Path.home()' in line or
                ('def get_real_user_home' in content and 'Path.home()' in line)
            )
            # Also check if this is in an except block after trying to import paths
            context_start = max(0, line_offset - 500)
            nearby_context = content[context_start:line_offset + len(line)]
            has_import_fallback = (
                'from utils.paths import' in nearby_context and
                'except ImportError' in nearby_context
            )
            if not is_string_literal and not is_fallback_pattern and not has_import_fallback:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF001",
                    "Use get_real_user_home() instead of Path.home() for sudo compatibility"
                ))

        # MF002: shell=True security risk
        # Only flag actual subprocess calls, not comments/docstrings/patterns
        if 'shell=True' in line and 'subprocess' in content:
            # Must look like actual code: subprocess.run(..., shell=True, ...)
            # Skip if: in docstring, comment, string literal, or pattern definition
            is_actual_call = (
                re.search(r'subprocess\.\w+\s*\([^)]*shell\s*=\s*True', line) or
                (stripped.startswith('subprocess.') and 'shell=True' in line) or
                ('shell=True' in line and '(' in line and ')' in line and 'subprocess' in line)
            )
            # Exclude comments and docstring-like content
            is_doc_or_comment = (
                stripped.startswith('#') or
                stripped.startswith('"""') or
                stripped.startswith("'''") or
                'Security:' in line or  # Common docstring pattern
                'NEVER' in line or      # Documentation
                'pattern' in line.lower() or
                line.strip().startswith('"') or
                line.strip().startswith("'")
            )
            if is_actual_call and not is_doc_or_comment:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF002",
                    "Avoid shell=True in subprocess calls - use list args instead"
                ))

        # MF003: Bare except clause
        if re.match(r'^\s*except\s*:\s*(#.*)?$', line):
            issues.append(LintIssue(
                filepath, lineno, Severity.WARNING, "MF003",
                "Bare except: clause - use 'except Exception:' at minimum"
            ))

        # MF004: subprocess.run/call/Popen without timeout
        subprocess_pattern = r'subprocess\.(run|call|Popen)\s*\('
        if re.search(subprocess_pattern, line):
            # Skip if marked as interactive or intentionally no timeout
            if '# Interactive' in line or '# no timeout' in line.lower():
                pass  # Skip interactive commands
            # Skip if it's inside a string (changelog, pattern definition)
            elif (stripped.startswith('"') or stripped.startswith("'") or
                  'SECURITY:' in line or 'IMPROVED:' in line or 'pattern' in line.lower()):
                pass  # Skip changelog/documentation/pattern strings
            else:
                # Look ahead for timeout in the same statement
                start_idx = line_offset
                if start_idx != -1:
                    # Get the call text (matching parens)
                    context = content[start_idx:start_idx + 500]
                    paren_count = 0
                    call_text = ""
                    for char in context:
                        call_text += char
                        if char == '(':
                            paren_count += 1
                        elif char == ')':
                            paren_count -= 1
                            if paren_count == 0:
                                break

                    # Check for timeout in call or kwargs unpacking nearby
                    has_timeout = 'timeout' in call_text
                    # Check for **kwargs pattern - look back for kwargs dict with timeout
                    if '**' in call_text:
                        kwargs_match = re.search(r'\*\*(\w+)', call_text)
                        if kwargs_match:
                            kwargs_name = kwargs_match.group(1)
                            # Look back in content for this dict definition with timeout
                            lookback = content[max(0, start_idx - 1000):start_idx]
                            if f"'{kwargs_name}'" in lookback or f'"{kwargs_name}"' in lookback:
                                pass  # Skip - complex case
                            elif f'{kwargs_name}' in lookback and 'timeout' in lookback:
                                has_timeout = True

                    if not has_timeout and 'Popen' not in line:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.WARNING, "MF004",
                            "subprocess call without timeout parameter"
                        ))

        # MF006: safe_import for first-party modules
        # First-party modules must use direct imports, not safe_import
        if 'safe_import(' in line and 'safe_import.py' not in filepath:
            first_party_prefixes = (
                "'utils.", "'commands.", "'gateway.", "'core.",
                "'launcher_tui.", "'config.", "'monitoring.", "'plugins.",
                "'cli.", "'agent.", "'amateur.", "'diagnostics.", "'updates.",
            )
            if any(prefix in line for prefix in first_party_prefixes):
                # Skip docstrings/comments/examples
                if not stripped.startswith('#') and not stripped.startswith('"') and not stripped.startswith("'"):
                    issues.append(LintIssue(
                        filepath, lineno, Severity.ERROR, "MF006",
                        "safe_import used for first-party module - use direct import instead"
                    ))

        # MF005: Removed — was GLib.idle_add check for GTK4 thread safety.
        # GTK4 was removed in v0.5.x; TUI (whiptail/dialog) is the only interface.

        # MF007: Direct TCPInterface creation (bypasses connection manager)
        # meshtasticd supports ONE TCP client — direct creation causes thrashing (Issue #17)
        if 'TCPInterface(' in line:
            # Allowlist: files that ARE the connection infrastructure
            conn_infrastructure = (
                'connection_manager.py', 'meshtastic_connection.py', 'connections.py',
            )
            # Files that use the global lock correctly (tracked, not violations)
            lock_aware_files = (
                'node_monitor.py', 'device_controller.py',
                'mesh_bridge.py',
            )
            basename = os.path.basename(filepath)
            is_infra = any(f in filepath for f in conn_infrastructure)
            is_lock_aware = any(f in filepath for f in lock_aware_files)
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            is_test = '/tests/' in filepath or 'test_' in basename
            if not is_infra and not is_lock_aware and not is_string and not is_comment and not is_test:
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF007",
                    "Direct TCPInterface() creation — use MeshtasticConnection from "
                    "connection_manager.py or acquire MESHTASTIC_CONNECTION_LOCK first (Issue #17)"
                ))

        # MF008: Raw systemctl for service state decisions (bypasses service_check)
        if 'systemctl' in line and 'subprocess' in line:
            basename = os.path.basename(filepath)
            # Only flag state-determining calls, not display-only (status --no-pager)
            is_state_check = (
                "'is-active'" in line or '"is-active"' in line or
                "'restart'" in line or '"restart"' in line or
                "'start'" in line or '"start"' in line or
                "'stop'" in line or '"stop"' in line or
                "'enable'" in line or '"enable"' in line
            )
            is_display_only = '--no-pager' in line or "'status'" in line or '"status"' in line
            is_service_check = 'service_check.py' in filepath
            is_string = stripped.startswith('"') or stripped.startswith("'")
            if is_state_check and not is_display_only and not is_service_check and not is_string:
                issues.append(LintIssue(
                    filepath, lineno, Severity.WARNING, "MF008",
                    "Raw systemctl call — use helpers from utils.service_check instead (Issue #20)"
                ))

        # MF009: RNS.Reticulum() without configdir
        # Without configdir, RNS reads user config with interfaces → EADDRINUSE (Issue #12)
        if 'Reticulum(' in line and 'configdir' not in line:
            basename = os.path.basename(filepath)
            is_test = '/tests/' in filepath or 'test_' in basename
            is_comment = stripped.startswith('#')
            is_string = stripped.startswith('"') or stripped.startswith("'")
            # Only flag actual code calls — pattern: assignment or standalone call
            # e.g. "self._reticulum = RNS.Reticulum(" or "reticulum = RNS.Reticulum("
            is_actual_call = bool(re.search(
                r'=\s*\w*\.?Reticulum\s*\(', line
            ))
            if not is_test and not is_comment and not is_string and is_actual_call:
                # Check if configdir is on the next few lines (multi-line call)
                line_idx = line_offset
                if line_idx != -1:
                    following = content[line_idx:line_idx + 300]
                    if 'configdir' not in following.split(')')[0]:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.ERROR, "MF009",
                            "RNS.Reticulum() without configdir= — will cause EADDRINUSE "
                            "when rnsd is running (Issue #12)"
                        ))

        # MF019: RNS.Reticulum() constructed outside the guarded chokepoint.
        # The RNS T2-isolate arc (ported from MeshForge, 2026-05-31) routes ALL
        # in-process RNS init through utils/rns_init.py::open_reticulum so a
        # wedged rnsd degrades (#68 fail-open) instead of hanging the calling
        # thread, and a foreign @rns owner fails loud (#69). Raw construction
        # elsewhere reintroduces the silent-hang class. Mirror of MF007.
        if 'Reticulum(' in line:
            basename = os.path.basename(filepath)
            is_test = '/tests/' in filepath or 'test_' in basename
            is_comment = stripped.startswith('#')
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_actual_call = bool(
                re.search(r'=\s*\w*\.?Reticulum\s*\(', line)
                or re.search(r'\breturn\s+\w*\.?Reticulum\s*\(', line)
            )
            # Allowlisted homes for an actual RNS.Reticulum() construction:
            #   - utils/rns_init.py — THE chokepoint (open_reticulum + the
            #     watchdog-guarded constructor).
            #   (rns_interfaces.py was allowlisted until 2026-09-28: its
            #   NomadNet probe now runs open_reticulum() in NomadNet's own
            #   interpreter — the exemption covered the #68 hang but not the
            #   #69 squat; TUI audit finding 7, MeshForge 2026-09-28.)
            chokepoint_files = (
                'utils/rns_init.py',
            )
            is_allowed = any(f in filepath for f in chokepoint_files)
            if (is_actual_call and not is_test and not is_comment
                    and not is_string and not is_allowed):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF019",
                    "RNS.Reticulum() constructed outside the guarded chokepoint "
                    "— use open_reticulum() from utils.rns_init (degrades on a "
                    "wedged rnsd instead of hanging the thread; #68/#69). If the "
                    "call is genuinely isolated, add it to the chokepoint "
                    "allowlist in lint.py + TestRNSReticulumChokepoint."
                ))

        # MF020: apply_config_and_restart() return value discarded in a TUI handler.
        # The function returns (success, msg) precisely so callers surface a
        # failed daemon restart; a bare-statement call drops it and feeds the
        # #74-#77 "hardcoded success after an unchecked action" defect class.
        # Honest pattern:
        #   ok, msg = apply_config_and_restart('meshtasticd')
        #   self.ctx.report_action(ok, "Applied", ..., "Restart Failed", msg)
        norm_path = filepath.replace(os.sep, '/')
        if 'launcher_tui/handlers/' in norm_path:
            if re.match(r'^_?apply_config_and_restart\s*\(', stripped):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF020",
                    "apply_config_and_restart() return (bool, msg) discarded — "
                    "bind 'ok, msg = ...' and surface restart failure via "
                    "ctx.report_action (honest-signal class, Issues #74-#77)"
                ))

        # MF011: _nomadnet_rns_checks.py must not contain repair/service logic
        if '_nomadnet_rns_checks.py' in filepath:
            repair_patterns = ['start_service(', 'stop_service(', 'enable_service(', 'chmod(']
            # subprocess is only flagged for service management commands
            subprocess_forbidden = ['systemctl', 'pkill', 'rnstatus', 'rnsd']
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            is_import = 'import' in line or 'safe_import' in line
            if not is_string and not is_comment and not is_import:
                for pattern in repair_patterns:
                    if pattern in line:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.ERROR, "MF011",
                            f"Repair logic in _nomadnet_rns_checks.py — move to "
                            f"_rns_repair.py or diagnostics handler"
                        ))
                        break
                if 'subprocess' in line:
                    for cmd in subprocess_forbidden:
                        if f"'{cmd}'" in line or f'"{cmd}"' in line:
                            issues.append(LintIssue(
                                filepath, lineno, Severity.ERROR, "MF011",
                                f"Service management subprocess in _nomadnet_rns_checks.py — "
                                f"move to _rns_repair.py or diagnostics handler"
                            ))
                            break

        # MF013: bare sqlite3.connect() must go through utils.db_helpers.connect_tuned
        # — closes the fleet-host 2026-04-26 wedge class (1.95 GB rollback-journal
        # DB stalled the sister service 16+ minutes in jbd2_log_wait_commit). The
        # helper itself uses sqlite3.connect (allowed); test fixtures may also.
        if 'sqlite3.connect(' in line:
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            basename = os.path.basename(filepath)
            # db_audit.py is the AUDITOR of what connect_tuned produces. It
            # opens each DB read-only (`file:...?mode=ro`) to read back
            # journal_mode/synchronous/journal_size_limit. Routing it through
            # connect_tuned would make it APPLY the very PRAGMAs it is
            # checking for — a checker consuming the artifact it validates,
            # the 2026-07-25 gen_fleet_hosts class. It must stay raw, and
            # read-only so it cannot mutate what it measures.
            allowlisted_files = {'db_helpers.py', 'db_audit.py'}
            in_tests = '/tests/' in filepath or basename.startswith('test_')
            if (not is_string and not is_comment and basename not in allowlisted_files
                    and not in_tests):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF013",
                    "Bare sqlite3.connect() — use utils.db_helpers.connect_tuned "
                    "(WAL + sync=NORMAL + 64MB journal cap)"
                ))

        # MF014: Direct MeshCore.create_serial / create_tcp / serial.Serial.
        # MeshCore has no daemon — anyone who opens the device wins exclusive
        # ownership. Direct opens outside meshcore_connection.py race against
        # the gateway handler. Use acquire_for_connect() + register_persistent()
        # for long-running owners, or MeshCoreConnection() for short-lived probes.
        basename_mc = os.path.basename(filepath)
        in_tests_mc = '/tests/' in filepath or basename_mc.startswith('test_')
        if not in_tests_mc:
            allowlisted_mc = {
                'meshcore_connection.py',  # IS the connection infrastructure
                'meshcore_handler.py',     # persistent owner — uses acquire_for_connect()
                'meshcore_radio.py',       # supervisor — Session 2 persistent owner
            }
            is_string_mc = stripped.startswith('"') or stripped.startswith("'")
            is_comment_mc = stripped.startswith('#')
            if not is_string_mc and not is_comment_mc and basename_mc not in allowlisted_mc:
                if 'MeshCore.create_serial(' in line or 'MeshCore.create_tcp(' in line:
                    issues.append(LintIssue(
                        filepath, lineno, Severity.ERROR, "MF014",
                        "Direct MeshCore.create_serial/create_tcp() — wrap in "
                        "acquire_for_connect() and call register_persistent() "
                        "from utils.meshcore_connection"
                    ))
                # Raw pyserial Serial() — only legitimate inside the probe helper.
                if re.search(r'\bserial\.Serial\(', line):
                    # The Meshtastic side uses pyserial too; allow files that
                    # don't touch MeshCore-class devices (/dev/ttyMeshCore,
                    # ttyACM/ttyUSB device-paths derived from MeshCore config).
                    is_meshcore_file = (
                        'meshcore' in filepath.lower()
                        or 'ttyMeshCore' in line
                    )
                    if is_meshcore_file:
                        issues.append(LintIssue(
                            filepath, lineno, Severity.ERROR, "MF014",
                            "Raw serial.Serial() on a MeshCore device — use "
                            "MeshCoreConnection() from utils.meshcore_connection"
                        ))

        # MF016: @patch('src.utils.paths.…') silently no-ops because production
        # code imports via `from utils.paths import …` and conftest puts only
        # `src/` on sys.path — `src.utils.paths` and `utils.paths` resolve to
        # different module objects with different ReticulumPaths class objects.
        # See sister-repo project_ci_red_2026_05_03_cascade.md for the full
        # diagnosis. Cure: patch at the consumer's namespace OR use bare
        # 'utils.paths.…'.
        basename_lc = os.path.basename(filepath)
        if (basename_lc.startswith('test_') or '/tests/' in filepath) and '@patch' in line:
            if re.search(r"@patch\(\s*['\"]src\.utils\.paths\.", line):
                issues.append(LintIssue(
                    filepath, lineno, Severity.ERROR, "MF016",
                    "@patch('src.utils.paths.…') silently no-ops — production "
                    "imports via 'from utils.paths import …' (different module "
                    "object). Use 'utils.paths.…' or patch at the consumer's "
                    "namespace (Issue: 2026-05-03 CI cascade)"
                ))

        # MF010: time.sleep() in daemon loops (should use _stop_event.wait())
        if 'time.sleep(' in line:
            is_string = stripped.startswith('"') or stripped.startswith("'")
            is_comment = stripped.startswith('#')
            if not is_string and not is_comment:
                # Check if we're inside a daemon loop method
                func_match = content.rfind('def ', 0, line_offset)
                if func_match != -1:
                    func_sig = content[func_match:func_match + 200].split('\n')[0]
                    daemon_patterns = ('_loop', '_run', 'run_forever', '_poll', '_monitor')
                    if any(p in func_sig for p in daemon_patterns):
                        issues.append(LintIssue(
                            filepath, lineno, Severity.WARNING, "MF010",
                            "time.sleep() in daemon loop — use _stop_event.wait() for clean shutdown"
                        ))

        return issues

    def lint_files(self, files: List[str]) -> List[LintIssue]:
        """Lint multiple files."""
        all_issues = []
        for f in files:
            if os.path.isfile(f):
                all_issues.extend(self.lint_file(f))
        return all_issues


def get_staged_files() -> List[str]:
    """Get list of staged Python files."""
    try:
        result = subprocess.run(
            ['git', 'diff', '--cached', '--name-only', '--diff-filter=ACM'],
            capture_output=True,
            text=True,
            timeout=10
        )
        files = [f for f in result.stdout.strip().split('\n') if f.endswith('.py')]
        return files
    except Exception:
        return []


def get_all_python_files(directory: str = 'src') -> List[str]:
    """Get all Python files in directory."""
    files = []
    for root, _, filenames in os.walk(directory):
        for f in filenames:
            if f.endswith('.py'):
                files.append(os.path.join(root, f))
    return files


# MF012: Context-loaded docs must stay small so per-conversation overhead is
# bounded. When a doc trips this cap, move the oldest fully-resolved issues to
# the companion archive file and leave a one-row summary in the in-file
# archived-issues table. DO NOT raise the limit to make a tripped check pass.
CONTEXT_DOC_LIMITS = {
    '.claude/foundations/persistent_issues.md': 40_000,
}


# MA017: hardened systemd units (ProtectHome=read-only) must whitelist all
# three canonical MeshAnchor data buckets in ReadWritePaths=. Ported from
# MeshForge MF017 (commit 2026-05-18 reliability sprint). The taxonomy
# matches db_inventory._meshanchor_*_dir() — the bucket-class contract.
#
# Drift between the code's data path (e.g. _meshanchor_data_dir() in
# utils/db_inventory.py) and the unit's ReadWritePaths= is the Issue #58
# class on the MeshForge side: a hardened service stays "active (running)"
# while every write fails in a callback exception. MeshAnchor has the
# same trap surface (meshanchor.service, meshcore-radio.service both
# declare ProtectHome=read-only) but lacked the lint rule until now.
#
# Audit rule: every hardened unit (ProtectHome=read-only or yes) with a
# ReadWritePaths= line must include all three meshanchor buckets. Use
# an inline "# audit-skip: <reason>" comment on the ReadWritePaths line
# to explicitly opt out for a service that genuinely needs less (the
# marker is the signal that the omission is deliberate, not drift).
MA017_REQUIRED_BUCKETS = (".config/meshanchor", ".local/share/meshanchor", ".cache/meshanchor")

# Where MeshAnchor stores systemd unit templates. Unlike MeshForge
# (which uses contrib/systemd/*.service.in), MeshAnchor keeps its
# units under scripts/*.service (no .in suffix; installed by
# install_noc.sh with operator-substituted values at install time).
MA017_UNIT_DIRS = ("scripts",)
MA017_UNIT_EXTENSIONS = (".service",)


def _audit_one_systemd_unit(
    rel_path: str,
    content: str,
    required_buckets: tuple,
) -> List[LintIssue]:
    """Audit one hardened systemd unit for ReadWritePaths bucket coverage.

    Returns issues for this unit only. Caller iterates units. Factored
    so a per-unit ``# audit-skip:`` marker doesn't suppress later units
    in the same run — the MeshForge port of MF017 had a `return` here
    that exited the whole audit function (pattern-audit Finding #4,
    2026-05-19).
    """
    issues: List[LintIssue] = []
    if 'ProtectHome=read-only' not in content and 'ProtectHome=yes' not in content:
        return issues

    whitelisted = []
    rwp_lineno = 0
    for lineno, line in enumerate(content.splitlines(), start=1):
        stripped = line.split('#', 1)[0].strip()
        if stripped.startswith('ReadWritePaths='):
            if '# audit-skip:' in line:
                return issues
            if rwp_lineno == 0:
                rwp_lineno = lineno
            rest = stripped[len('ReadWritePaths='):]
            whitelisted.extend(rest.split())

    if not whitelisted:
        return issues

    for bucket in required_buckets:
        if not any(bucket in p for p in whitelisted):
            issues.append(LintIssue(
                rel_path, rwp_lineno, Severity.ERROR, "MA017",
                f"hardened systemd unit (ProtectHome=read-only) missing "
                f"'{bucket}' in ReadWritePaths= — Issue #58 class. Add "
                f"the bucket explicitly, OR mark the omission deliberate "
                f"with an inline '# audit-skip: <reason>' comment.",
            ))
    return issues


def check_systemd_sandbox_paths(repo_root: str = '.') -> List[LintIssue]:
    """MA017: hardened systemd units must whitelist all three meshanchor data buckets."""
    issues: List[LintIssue] = []
    for unit_dir in MA017_UNIT_DIRS:
        full_dir = os.path.join(repo_root, unit_dir)
        if not os.path.isdir(full_dir):
            continue
        for fname in sorted(os.listdir(full_dir)):
            if not any(fname.endswith(ext) for ext in MA017_UNIT_EXTENSIONS):
                continue
            full = os.path.join(full_dir, fname)
            rel_path = os.path.relpath(full, repo_root)
            try:
                with open(full, 'r', encoding='utf-8') as f:
                    content = f.read()
            except OSError:
                continue
            issues.extend(_audit_one_systemd_unit(
                rel_path, content, MA017_REQUIRED_BUCKETS,
            ))
    return issues


# ─────────────────────────────────────────────────────────────────────────
# MA022: pip/apt hygiene in shell installers (install-hardening arc, ported
# from MeshForge MF022). Shell scripts must route package installs through
# scripts/lib/install_common.sh so pip-presence (ensure_pip), PEP 668, and the
# REAL exit code are handled — the fresh-user "had to install pip by hand"
# failure + the `pip … | tail` exit-code mask. `lint_file` is .py-only, so
# (like MA017) MA022 scans shell files via its own full-tree pass.
# ─────────────────────────────────────────────────────────────────────────
MA022_SCAN_EXTENSIONS = {'.sh', '.bash'}
MA022_EXCLUDE_DIRS = {
    '.git', 'venv', '.venv', '__pycache__', 'node_modules', '.pytest_cache',
    '.tox', '.cache', '.mypy_cache', '.ruff_cache', 'dist', 'build', '.eggs',
}

# The lib DEFINES the sanctioned wrappers (it legitimately constructs `pip
# install` / `apt-get install`); lint.py + the rule's own test carry example
# strings. Exempt them.
MA022_ALLOWED_FILES = {
    'scripts/lib/install_common.sh',
    'scripts/lint.py',
    'tests/test_lint_ma022.py',
}

MA022_PIPE_MASK = re.compile(r'\bpip3?\s+install\b.*\|\s*(tail|head)\b')
MA022_BARE_PIP = re.compile(r'\bpip3?\s+install\b')
MA022_APT_SWALLOW = re.compile(r'\bapt(-get)?\s+install\b.*&>\s*/dev/null')


def _ma022_match_in_quotes(line: str, pos: int) -> bool:
    """True when the match at `pos` sits inside a quoted string — i.e. it is a
    fix-hint / echo / dry-run preview, not an actual command. An odd count of
    quotes before the match means we are inside one."""
    prefix = line[:pos]
    return (prefix.count('"') % 2 == 1) or (prefix.count("'") % 2 == 1)


def _check_pip_invocations_in_file(filepath: str, rel_path: str) -> List[LintIssue]:
    issues: List[LintIssue] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            for lineno, line in enumerate(f, 1):
                if line.lstrip().startswith('#'):
                    continue
                m = MA022_PIPE_MASK.search(line)
                if m and not _ma022_match_in_quotes(line, m.start()):
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.ERROR, "MA022",
                        "pip install piped to tail/head masks pip's exit code — route "
                        "through mf_pip_install (scripts/lib/install_common.sh) and check rc",
                    ))
                    continue
                m = MA022_BARE_PIP.search(line)
                if (m and not _ma022_match_in_quotes(line, m.start())
                        and '-m pip' not in line and 'mf_pip_install' not in line):
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.WARNING, "MA022",
                        "bare 'pip install' in a shell script — route through mf_pip_install "
                        "(scripts/lib/install_common.sh) for pip-presence + PEP 668 + checked rc",
                    ))
                    continue
                m = MA022_APT_SWALLOW.search(line)
                if m and not _ma022_match_in_quotes(line, m.start()):
                    issues.append(LintIssue(
                        rel_path, lineno, Severity.WARNING, "MA022",
                        "apt-get install with &>/dev/null hides the failure reason — "
                        "use mf_apt_install (scripts/lib/install_common.sh)",
                    ))
    except (IOError, OSError):
        pass
    return issues


def _ma022_exempt(rel_path: str) -> bool:
    if rel_path in MA022_ALLOWED_FILES:
        return True
    ext = os.path.splitext(rel_path)[1].lower()
    return ext not in MA022_SCAN_EXTENSIONS


def check_pip_invocations_full_tree(repo_root: str = '.') -> List[LintIssue]:
    """MA022: scan the whole repo tree's shell scripts for pip/apt hygiene."""
    issues: List[LintIssue] = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in MA022_EXCLUDE_DIRS]
        rel_root = os.path.relpath(root, repo_root)
        for filename in files:
            rel_path = os.path.normpath(os.path.join(rel_root, filename)) if rel_root != '.' else filename
            if _ma022_exempt(rel_path):
                continue
            issues.extend(_check_pip_invocations_in_file(os.path.join(root, filename), rel_path))
    return issues


def check_context_doc_sizes(repo_root: str = '.') -> List[LintIssue]:
    """MF012: enforce char-size caps on docs routinely loaded into model context."""
    issues: List[LintIssue] = []
    for rel_path, limit in CONTEXT_DOC_LIMITS.items():
        full = os.path.join(repo_root, rel_path)
        if not os.path.isfile(full):
            continue
        try:
            size = os.path.getsize(full)
        except OSError:
            continue
        if size > limit:
            issues.append(LintIssue(
                rel_path, 0, Severity.ERROR, "MF012",
                f"File is {size:,} chars (limit {limit:,}). "
                f"Move oldest resolved issues to the archive; do not raise the limit.",
            ))
    return issues


def check_exact_positions() -> List[LintIssue]:
    """MF031: no exact map position in any tracked file, .claude/ included
    (2026-12-26: a home, to the metre, was the example in two screens for a
    year). The whole index in every mode; delegates to position_check.py.
    Could not look = an ERROR: the hook shows errors only, and a leak cannot
    be called back."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    try:
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "mf_position_check", os.path.join(script_dir, "position_check.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        hits = mod.check(Path(script_dir).parent)
    except Exception as e:  # noqa: BLE001
        return [LintIssue("scripts/position_check.py", 0, Severity.ERROR, "MF031",
                          f"position check could not look: {type(e).__name__}")]
    return [LintIssue(f, n, Severity.ERROR, "MF031",
                      "exact map position (5+ decimals): use a public place, 4 decimals "
                      "at most; a home or a site, 2") for f, n in hits]


def check_version_consistency(repo_root: str = '.') -> List[LintIssue]:
    """MF024: the version SSOT must agree with pyproject + README badge/heading.
    Prevents version drift (mirrored from MeshForge, the lead repo). Delegates to
    scripts/version_consistency_check.py (byte-identical across the fleet's repos;
    auto-detects the SSOT file)."""
    issues: List[LintIssue] = []
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        import version_consistency_check as vcc
    except ImportError as e:
        return [LintIssue("scripts/version_consistency_check.py", 0, Severity.WARNING,
                          "MF024", f"version guard unavailable: {e}")]
    ssot, problems = vcc.check(repo_root)
    if ssot is None:
        return [LintIssue("(version)", 0, Severity.ERROR, "MF024", problems[0])]
    for msg in problems:
        issues.append(LintIssue("(version)", 0, Severity.ERROR, "MF024", msg))
    return issues


# ─────────────────────────────────────────────────────────────────────────
# MF023: serving never blocks on collection — bounded-collect chokepoint.
#
# The meshtastic interface constructor blocks until the full nodedb sync, and a
# wedged daemon can stall it up to its ~900s idle cap. If a serving/collection
# path creates that interface OUTSIDE the bounded worker, it can pin the map
# collector's _collect_lock and wedge every /api/nodes/geojson +
# /api/network/topology request behind it (the 2026-06-23 MeshForge moc1 spin).
# So the blocking create (_create_interface) must live ONLY inside
# _collect_interface_bounded. Mirror of MF019's chokepoint shape. AST-scoped
# because the rule is "which function is this call in", not a regex. Ported
# from MeshForge 2026-06-23.
# ─────────────────────────────────────────────────────────────────────────
MF023_SCAN_FILES = (
    os.path.join('src', 'utils', '_map_collector_meshtastic.py'),
)
MF023_BOUNDED_HELPER = '_collect_interface_bounded'
MF023_BLOCKING_CALLS = {'_create_interface'}


def _mf023_call_name(func) -> str:
    """Last attribute/name of a call target: manager._create_interface -> the
    attr; TCPInterface(...) -> the name. '' for anything else."""
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ''


def _mf023_scan_file(filepath: str, rel_path: str) -> List[LintIssue]:
    issues: List[LintIssue] = []
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            src = f.read()
    except (IOError, OSError):
        return issues
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return issues  # py_compile / the parser-based rules surface syntax errors

    def walk(node, func_stack):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Nested fns (e.g. the bounded helper's _worker) inherit the
                # ancestry, so a call inside _worker still counts as "inside
                # _collect_interface_bounded".
                walk(child, func_stack + [child.name])
                continue
            if isinstance(child, ast.Call):
                name = _mf023_call_name(child.func)
                if name in MF023_BLOCKING_CALLS and MF023_BOUNDED_HELPER not in func_stack:
                    issues.append(LintIssue(
                        rel_path, child.lineno, Severity.ERROR, "MF023",
                        f"'{name}()' (blocking meshtastic nodedb sync) called "
                        f"outside {MF023_BOUNDED_HELPER}() — serving must never "
                        f"block on collection. Route it through the bounded "
                        f"helper so a wedged daemon can't pin _collect_lock (the "
                        f"2026-06-23 MeshForge moc1 spin). If a new call site is "
                        f"genuinely bounded/isolated, add it to "
                        f"MF023_BLOCKING_CALLS' allowlist in lint.py + "
                        f"TestServingNeverBlocksOnCollection."
                    ))
            walk(child, func_stack)

    walk(tree, [])
    return issues


def check_bounded_collect_chokepoint(repo_root: str = '.') -> List[LintIssue]:
    """MF023: confine the blocking meshtastic nodedb sync to the bounded helper."""
    issues: List[LintIssue] = []
    for rel in MF023_SCAN_FILES:
        full = os.path.join(repo_root, rel)
        if os.path.isfile(full):
            r = os.path.relpath(full, repo_root).replace(os.sep, '/')
            issues.extend(_mf023_scan_file(full, r))
    return issues


# ─────────────────────────────────────────────────────────────────────────
# MF025: the file-size ratchet (ported from MeshForge 2026-07-13). CLAUDE.md
# has said "ALWAYS split files exceeding 1,500 lines" since the foundation
# docs — but nothing enforced it. A rule that lives in model memory is a
# house of cards across model handoffs; this compiles it down to the harness
# (model-agnostic-harness principle). Ratchet shape mirrors the MeshForge
# MF018 baseline: known offenders are FROZEN at their 2026-07-13 line counts
# and may only shrink; everything else (and any new file) fails above the
# limit. When an arc splits a baseline file, delete its entry. DO NOT add
# entries to grant new headroom — split the file.
# ─────────────────────────────────────────────────────────────────────────
MF025_LINE_LIMIT = 1_500

# Frozen 2026-07-13. Entries may only shrink or be deleted — NEVER add one to
# grant headroom; split the file. Both original offenders were split under the
# 1,500-line cap 2026-07-14 (prometheus_exporter → metrics_http_handler;
# map_data_collector → _map_collector_config / MapCollectorConfigMixin), so the
# baseline is now EMPTY: every src/ python file must be <= 1,500 lines.
MF025_BASELINE = {}

# ─────────────────────────────────────────────────────────────────────────
# MF025 split hints — per-file guidance delivered AT THE MOMENT OF THE
# DECISION, because that is the only moment anyone is listening.
#
# ⚠️ Why this exists (2026-09-18, and the evidence is a diff, not a theory):
# a session added a ~25-line comment to rns_bridge.py explaining a live RF
# echo loop, tripped this rule at 1,515 lines, and did NOT split the file.
# It moved the rationale into base_handler.py, then — still 3 over — reworded
# a log string and joined a paren to land on exactly 1,500. Pure line-golf.
# That session had read CLAUDE.md's "ALWAYS split files exceeding 1,500
# lines" an hour earlier.
#
# The lesson generalises: splitting is expensive, trimming is free, and the
# cheapest lines to cut are always the ones carrying no executable weight —
# the comments and docstrings, i.e. the WHY. On a codebase whose whole
# discipline is "record why so the next reader does not re-pay", the cheapest
# path to satisfying this cap erodes precisely what the project values most.
# A bare "split the file" also invites INVENTING a seam, which scatters one
# concept across files — the "guard on one leg and not its twin" defect class
# that cost three separate bugs in that same session.
#
# So: when a file has a KNOWN answer, say the answer here. A file at exactly
# the cap cannot document its own situation in its own docstring (any added
# line fails), so this dict is the only place the note can live.
#
# Keys are repo-relative paths; every key must name a real file
# (TestSplitHintsAreNotStale) so a hint can never outlive its subject.
# ─────────────────────────────────────────────────────────────────────────
MF025_SPLIT_HINTS = {
    'src/gateway/rns_bridge.py': (
        "⚠️ Do NOT invent a seam, and do NOT trim comments to fit. MeshForge "
        "ALREADY split this file and runs the result on 9 boxes: port "
        "`_rns_bridge_xform.py` (MessageTransformMixin — _process_mesh_to_rns, "
        "_process_rns_to_mesh, _requeue_failed_message and the dedup/identity/"
        "session predicates; MF rns_bridge.py sits at ~1,400 after it). This is "
        "a PARITY PORT, not a design decision. See the 2026-09-18 parity row in "
        ".claude/audits/review_provenance.md."
    ),
    'src/gateway/meshcore_handler.py': (
        "⚠️ Do NOT trim comments to fit. Unlike rns_bridge.py there is NO "
        "upstream seam to port — MeshAnchor is the LEAD for MeshCore (9 "
        "meshcore_* modules here vs 2 in MeshForge), so MF's smaller handler is "
        "a thinner implementation, not a proven split. A split here is a real "
        "design decision: find a seam with meaning, or say plainly that the "
        "file earns its size. Seams taken so far: egress → "
        "meshcore_outbound_mixin.py (2026-10-24), DM ack → "
        "meshcore_dm_ack_mixin.py, radio ops → meshcore_radio_ops_mixin.py."
    ),
}


def check_file_size_ratchet(files: List[str], repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF025: fail when a src/ python file exceeds 1,500 lines (or, for a
    frozen-baseline offender, exceeds its frozen size).

    repo_root defaults to THIS script's repo, not the cwd — a cwd-relative
    default silently mis-shapes `rel` for absolute-path args run from
    elsewhere, and the startswith('src/') filter then skips every file
    (gate reads green while checking nothing — the MF024 lesson)."""
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    issues: List[LintIssue] = []
    for f in files:
        rel = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        rel = rel.replace(os.sep, '/')
        if not rel.startswith('src/') or not rel.endswith('.py'):
            continue
        if not os.path.isfile(f):
            continue
        try:
            with open(f, 'r', encoding='utf-8', errors='ignore') as fh:
                lines = sum(1 for _ in fh)
        except (IOError, OSError):
            continue
        limit = max(MF025_LINE_LIMIT, MF025_BASELINE.get(rel, 0))
        if lines > limit:
            frozen = rel in MF025_BASELINE
            issues.append(LintIssue(
                rel, lines, Severity.ERROR, "MF025",
                f"{lines:,} lines exceeds the "
                f"{'frozen baseline of ' + format(limit, ',') if frozen else '1,500-line cap'}"
                f" — split the file (CLAUDE.md size rule). The baseline only "
                f"shrinks; do not add or raise entries to grant headroom."
                + (f" {MF025_SPLIT_HINTS[rel]}" if rel in MF025_SPLIT_HINTS
                   else ""),
            ))
    return issues


# MF026: config/state persistence must be ATOMIC. Ported from MeshForge (which
# ported it from the meshing_around_meshforge client repo, 2026-07-16 MED3): a
# CONFIG or STATE file written with a truncating in-place write (os.O_TRUNC, or
# `open(path, "w")` + json/yaml.dump / .write) is left torn or empty if the box
# loses power mid-write — a real event on the fleet's SD-card Pis. Route through
# `utils.paths.atomic_write_text` (temp-in-same-dir + fsync + os.replace).
#
# Two legs: (1) `os.O_TRUNC` BANNED outright. (2) `open(<config path>, "w")` is
# ratcheted against a FROZEN baseline (MF025-style); the hints separate real
# config writes from the repo's benign report/cache/pid/log writes. Baseline only
# SHRINKS; a NEW config write fails. A genuinely-atomic line (writes a temp it
# then os.replace()s) may carry a trailing `# atomic-write-ok` marker.
MF026_OTRUNC = re.compile(r'\bos\.O_TRUNC\b')
MF026_OPENW = re.compile(r'open\(([^,]+),\s*["\']w["\']')
MF026_HINT = re.compile(r'(conf|config|overlay|state|settings|deployment|acl|credential|psk)', re.I)
MF026_EXCL = re.compile(
    r'(output|tmp|temp|cache|pid|log|report|\.html|\.csv|\.geojson|\.png|'
    r'nodes_path|edges_path|visuali[sz]|export|history|snapshot|status)', re.I)
MF026_MARKER = '# atomic-write-ok'

# Frozen 2026-07-16. Entries may only SHRINK (route the write through
# atomic_write_text and drop the entry) — never add one to grant headroom.
MF026_BASELINE = {
    'src/gateway/config.py': 1,
    'src/launcher.py': 1,
    'src/launcher_tui/handlers/ai_tools.py': 1,
    'src/launcher_tui/handlers/mqtt.py': 1,
    'src/monitor.py': 1,
    'src/plugins/eas_alerts.py': 1,
    'src/utils/webhooks.py': 1,
}


def check_config_atomicity(files: List[str], repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF026: torn-write guard for config/state persistence (see notes above)."""
    if repo_root is None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    issues: List[LintIssue] = []
    for f in files:
        rel = os.path.relpath(f, repo_root) if os.path.isabs(f) else f
        rel = rel.replace(os.sep, '/')
        if not rel.startswith('src/') or not rel.endswith('.py'):
            continue
        if not os.path.isfile(f):
            continue
        try:
            with open(f, 'r', encoding='utf-8', errors='ignore') as fh:
                lines = fh.read().splitlines()
        except (IOError, OSError):
            continue
        config_writes = 0
        for i, line in enumerate(lines, 1):
            if MF026_MARKER in line:
                continue
            if MF026_OTRUNC.search(line):
                issues.append(LintIssue(
                    rel, i, Severity.ERROR, "MF026",
                    "os.O_TRUNC truncating write — route through "
                    "utils.paths.atomic_write_text (temp + os.replace).",
                ))
                continue
            m = MF026_OPENW.search(line)
            if m and MF026_HINT.search(m.group(1)) and not MF026_EXCL.search(m.group(1)):
                config_writes += 1
        baseline = MF026_BASELINE.get(rel, 0)
        if config_writes > baseline:
            frozen = rel in MF026_BASELINE
            issues.append(LintIssue(
                rel, 0, Severity.ERROR, "MF026",
                f"{config_writes} non-atomic config/state open('w') write(s) — "
                f"baseline {baseline}. Route new config/state writes through "
                f"utils.paths.atomic_write_text (temp + fsync + os.replace). The "
                f"baseline only shrinks"
                + (" (this file has a frozen baseline)." if frozen else "."),
            ))
    return issues


def check_probe_fail_dark(files: List[str],
                          repo_root: Optional[str] = None) -> List[LintIssue]:
    """MF027: a health check's error path must leave a witness, never go dark.

    MeshAnchor shape of the MF twin's MF027 (build:fix doctrine 2026-07-29;
    the #80 class — degraded state mapped to a valid-looking value). MF's
    probes tri-state via ``note_disposition``; MA's ``HealthResult`` is
    binary, and its documented self-guard convention is HEALTHY-WITH-REASON:
    an unobservable channel returns ``HealthResult(healthy=True,
    reason="<greppable blindness>")`` so "observed clean" and "could not
    look" stay distinguishable (see check_user_timer_unit_failing).

    The dark shape here: an ``except`` handler in a ``check_*`` function
    returning ``HealthResult(healthy=True)`` with NO (or empty) reason — a
    failed observation byte-identical to observed-healthy at every consumer,
    forever (honest_failure_modes #2/#9). ``healthy=False`` from a handler
    is the check FIRING (loud, allowed); a dynamic ``healthy=`` expression
    is a judgment the lint cannot see (allowed); a bare ``return None`` in a
    handler is also flagged — callers expect a HealthResult.

    Scope: src/utils/active_health_probe*.py. AST-based; unparseable files
    are skipped (the syntax error fails the commit elsewhere). Born on a
    surveyed-clean tree (0 dark / 14 witnessed, 2026-07-29) — a pure pin.
    """
    issues: List[LintIssue] = []

    def _dark_healthresult(call: ast.Call) -> bool:
        fname = getattr(call.func, 'id', getattr(call.func, 'attr', ''))
        if fname != 'HealthResult':
            return False
        healthy = None
        reason = None
        if call.args and isinstance(call.args[0], ast.Constant):
            healthy = call.args[0].value
        for kw in call.keywords:
            if kw.arg == 'healthy' and isinstance(kw.value, ast.Constant):
                healthy = kw.value.value
            if kw.arg == 'reason':
                reason = kw.value
        if healthy is not True:
            return False        # firing or dynamic — not dark
        if reason is None:
            return True         # no reason at all
        return isinstance(reason, ast.Constant) and not reason.value

    for path in files:
        base = os.path.basename(path)
        if not (base.startswith('active_health_probe') and base.endswith('.py')):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                tree = ast.parse(fh.read())
        except (OSError, SyntaxError):
            continue
        for fn in ast.walk(tree):
            if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and fn.name.startswith('check_')):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.ExceptHandler):
                    continue
                for ret in [n for n in ast.walk(node)
                            if isinstance(n, ast.Return)]:
                    dark_none = (ret.value is None
                                 or (isinstance(ret.value, ast.Constant)
                                     and ret.value.value is None))
                    dark_hr = (isinstance(ret.value, ast.Call)
                               and _dark_healthresult(ret.value))
                    if dark_none or dark_hr:
                        issues.append(LintIssue(
                            path, ret.lineno, Severity.ERROR, 'MF027',
                            f"{fn.name}: except-handler returns "
                            f"{'None' if dark_none else 'HealthResult(healthy=True) with no reason'}"
                            f" — a failed observation reads as healthy at "
                            f"every consumer, forever (fail-dark; "
                            f"honest_failure_modes #2/#9). Return healthy-"
                            f"with-REASON naming the blindness (the "
                            f"journal_unobservable convention)."))
    return issues


def main():
    parser = argparse.ArgumentParser(description='MeshAnchor Linter')
    parser.add_argument('files', nargs='*', help='Files to lint')
    parser.add_argument('--all', action='store_true',
                        help='Lint all Python files in src/ and scripts/')
    parser.add_argument('--staged', action='store_true', help='Lint staged files only')
    parser.add_argument('--format', choices=['text', 'json', 'github'], default='text',
                       help='Output format')
    parser.add_argument('--severity', choices=['error', 'warning', 'info'], default='info',
                       help='Minimum severity to report')
    args = parser.parse_args()

    # Determine files to lint
    if args.all:
        # ⚠️ src/ AND scripts/. Until 2026-09-18 this was src/ only, so
        # NOTHING under scripts/ was covered by the pre-push check CLAUDE.md
        # names as the lint gate ("Lint green? — lint.py --all exits 0"),
        # while --staged covered it — meaning a rule was enforced only on
        # files someone happened to touch. An instrument reporting "clean"
        # over a scope narrower than its own name is the detector-blind class
        # aimed at our own gate. Ported from MeshForge eed28145, where a raw
        # RNS.Reticulum() (MF019) sat unseen in scripts/ for a full session.
        # Pinned by TestLintAllCoversScripts in tests/test_lint_scope.py.
        files = get_all_python_files('src') + get_all_python_files('scripts')
    elif args.staged:
        files = get_staged_files()
    elif args.files:
        files = args.files
    else:
        # Default: lint src/
        files = get_all_python_files('src')

    # MF031 before the early return: a commit of notes alone can carry a position
    positions = check_exact_positions()
    if not files:
        print("No Python files to lint.")
        for issue in positions:
            print(issue)
        return 1 if any(i.severity == Severity.ERROR for i in positions) else 0

    # Run linter
    linter = MeshAnchorLinter()
    issues = linter.lint_files(files)
    issues.extend(positions)

    # MF012: doc-size cap (skip in --staged mode — only relevant to whole-repo checks)
    if not args.staged:
        issues.extend(check_context_doc_sizes())

    # MF024: version SSOT vs pyproject/README drift (repo-level; mirrored from
    # MeshForge). Whole-repo only.
    if not args.staged:
        issues.extend(check_version_consistency())

    # MA017: hardened-systemd-unit sandbox path audit (skip in --staged
    # mode — only relevant when whole-repo state is being checked).
    if not args.staged:
        issues.extend(check_systemd_sandbox_paths())

    # MA022: shell-installer pip/apt hygiene (.sh/.bash); full-tree like MA017.
    if not args.staged:
        issues.extend(check_pip_invocations_full_tree())

    # MF025: file-size ratchet (1,500-line cap, frozen offender baseline).
    # Cheap (line counts of the files already selected), so it runs in both
    # whole-tree and --staged modes — a file blowing past the cap must fail
    # in the same commit that grew it.
    issues.extend(check_file_size_ratchet(files))

    # MF026: config/state torn-write guard (O_TRUNC ban + non-atomic config
    # open('w') ratchet). Ported from MeshForge; cheap per-file scan, both modes.
    issues.extend(check_config_atomicity(files))

    # MF023: bounded-collect chokepoint. Scans one fixed file (cheap), so run
    # it in both whole-tree and --staged modes — an unbounded interface create
    # sneaking into a serving path must always fail.
    issues.extend(check_bounded_collect_chokepoint())

    # MF027: health-check fail-dark guard (except-handler returning
    # HealthResult(healthy=True) with no reason, or None). MA shape of the
    # MF twin's rule; cheap AST pass over active_health_probe* only, both
    # modes — a dark error path must fail in the commit that writes it.
    issues.extend(check_probe_fail_dark(files))

    # Filter by severity
    severity_order = {'error': 0, 'warning': 1, 'info': 2}
    min_severity = severity_order[args.severity]
    issues = [i for i in issues if severity_order[i.severity.value] <= min_severity]

    # Output results
    if args.format == 'json':
        import json
        print(json.dumps([{
            'file': i.file,
            'line': i.line,
            'severity': i.severity.value,
            'code': i.code,
            'message': i.message
        } for i in issues], indent=2))
    elif args.format == 'github':
        for issue in issues:
            level = 'error' if issue.severity == Severity.ERROR else 'warning'
            print(f"::{level} file={issue.file},line={issue.line}::{issue.code}: {issue.message}")
    else:
        for issue in issues:
            print(issue)

    # Summary
    errors = sum(1 for i in issues if i.severity == Severity.ERROR)
    warnings = sum(1 for i in issues if i.severity == Severity.WARNING)

    if issues:
        print(f"\nFound {len(issues)} issues ({errors} errors, {warnings} warnings)")

    # Exit with error if there are errors
    return 1 if errors > 0 else 0


if __name__ == '__main__':
    sys.exit(main())
