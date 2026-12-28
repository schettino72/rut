import logging
import os
import re
import sys
import tempfile
import time
import unittest
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

_file_re = re.compile(r'^(\s*File ")(.+)(",\s*line\s*)(\d+)(?:(,\s*in\s*)(.+))?$')
_exc_re = re.compile(r'^(\w+(?:Error|Exception))\b(.*)')


def _colorize_exc_line(exc_line):
    """Colorize an exception line: class name in bold yellow, message in red."""
    result = Text("    ")
    m = _exc_re.match(exc_line)
    if m:
        result.append(m.group(1), style="bold yellow")
        result.append(m.group(2), style="red")
    else:
        result.append(exc_line, style="red")
    return result


def _clean_traceback(tb_string):
    """Strip internal unittest/rutlib frames from a traceback string.

    Keeps only user code frames. If all frames are internal, returns the
    original traceback unchanged.
    """
    lines = tb_string.splitlines(keepends=True)
    cleaned = []
    skip_next = False
    internal_patterns = ('/unittest/', '/rutlib/')
    for line in lines:
        if skip_next:
            skip_next = False
            continue
        if line.strip().startswith('File "'):
            if any(p in line for p in internal_patterns):
                skip_next = True
                continue
        cleaned.append(line)
    # If we stripped everything except the header and exception line, fall back
    user_frames = [ln for ln in cleaned if ln.strip().startswith('File "')]
    if not user_frames and any(ln.strip().startswith('File "') for ln in lines):
        return tb_string
    return ''.join(cleaned)


def _append_file_line(result, match):
    """Append a parsed File line as compact path:line in func."""
    _prefix, path, _mid, lineno, _in_part, func = match.groups()
    rel = os.path.relpath(path)
    if rel.startswith('..'):
        rel = path
    sep = rel.rfind('/')
    if sep >= 0:
        directory = rel[:sep + 1]
        filename = rel[sep + 1:]
    else:
        directory = ''
        filename = rel
    file_url = f"file://{os.path.abspath(rel)}"
    if directory:
        result.append(directory, style="dim")
    result.append(filename, style=f"bold cyan link {file_url}")
    result.append(":", style="dim")
    result.append(lineno, style="yellow")
    if func:
        result.append(" in ", style="dim")
        result.append(func, style="cyan")
    result.append('\n')


def _colorize_diff(tb_string, verbose=False):
    """Return a rich.text.Text with colorized diff lines.

    When a '? ' pointer line follows a '-' or '+' line, the pointer
    characters (^, +, -, ~) mark which chars differ.  Instead of showing
    the '?' line, we highlight those chars with a background on the
    preceding line.

    When verbose is False, the Traceback header is dropped and prose lines
    between the exception and the diff are suppressed.
    """
    result = Text()
    lines = tb_string.splitlines(keepends=True)
    after_exception = False
    has_diff = False
    i = 0
    while i < len(lines):
        stripped = lines[i].rstrip('\n')
        if not stripped:
            i += 1
            continue
        # Peek ahead for a ? pointer line
        pointer = None
        if i + 1 < len(lines) and lines[i + 1].rstrip('\n').startswith('? '):
            pointer = lines[i + 1].rstrip('\n')

        if stripped.startswith('- '):
            if pointer:
                _append_highlighted(result, stripped, pointer, "white on #3b1219", "bold white on #72232d")
                i += 2
            else:
                result.append(stripped + '\n', style="white on #3b1219")
                i += 1
        elif stripped.startswith('+ '):
            if pointer:
                _append_highlighted(result, stripped, pointer, "white on #122b17", "bold white on #1f6b2b")
                i += 2
            else:
                result.append(stripped + '\n', style="white on #122b17")
                i += 1
        elif stripped.startswith('? '):
            # Orphan ? line (no preceding +/- consumed it), skip
            i += 1
        elif stripped.startswith('Traceback '):
            if verbose:
                result.append(stripped + '\n', style="dim")
            i += 1
        else:
            file_m = _file_re.match(stripped)
            exc_m = _exc_re.match(stripped)
            if file_m:
                _append_file_line(result, file_m)
            elif exc_m and not after_exception:
                result.append(exc_m.group(1), style="bold yellow")
                result.append(exc_m.group(2) + '\n')
                after_exception = True
                has_diff = any(
                    lines[j].rstrip('\n').startswith(('- ', '+ '))
                    for j in range(i + 1, len(lines))
                )
            elif stripped.startswith((' ', '\t')) and not after_exception:
                # Indented code line in traceback (unstyled, distinct from dim File parts)
                result.append(stripped + '\n')
            elif stripped.startswith((' ', '\t')) and after_exception:
                # Diff context line (after exception)
                result.append(stripped + '\n', style="dim")
            elif after_exception and has_diff and not verbose:
                # Prose between exception and diff — suppress
                pass
            else:
                result.append(lines[i])
            i += 1
    return result


def _append_highlighted(result, content_line, pointer_line, base_style, highlight_style):
    """Append a diff line, highlighting chars marked by the ? pointer."""
    pointer = pointer_line[2:]  # strip '? ' prefix
    prefix = content_line[:2]   # '- ' or '+ '
    body = content_line[2:]

    result.append(prefix, style=base_style)
    for j, ch in enumerate(body):
        if j < len(pointer) and pointer[j] in ('^', '+', '-', '~'):
            result.append(ch, style=highlight_style)
        else:
            result.append(ch, style=base_style)
    result.append('\n', style=base_style)


_GLYPHS = {
    "pass_mark": ("✔", "OK"),
    "fail_mark": ("✖", "X"),
    "uptodate": ("⚡", "*"),
    "dash": ("─", "-"),
}


def _can_encode(text, encoding):
    """Return True if text can be encoded with encoding without error."""
    if not encoding:
        return False
    try:
        text.encode(encoding)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _safe_str(text, encoding):
    """Return text safe to encode with encoding, escaping unencodable characters."""
    if not encoding:
        return text.encode("ascii", errors="backslashreplace").decode("ascii")
    try:
        text.encode(encoding)
        return text
    except UnicodeEncodeError:
        return text.encode(encoding, errors="backslashreplace").decode(encoding)
    except LookupError:
        return text.encode("ascii", errors="backslashreplace").decode("ascii")


def _resolve_glyphs(console):
    """Resolve output glyphs, falling back to ASCII when console encoding lacks them."""
    encoding = getattr(console, "encoding", None)
    return {
        name: unicode_glyph if _can_encode(unicode_glyph, encoding) else ascii_glyph
        for name, (unicode_glyph, ascii_glyph) in _GLYPHS.items()
    }


def _test_header(test_id, label, width, dash="─"):
    """Build a rule-style header line.

    ── test_module ──────── TestClass.test_method ──────── FAIL ──
    """
    style = "red"

    # Split test_id into module name and Class.method
    parts = test_id.split('.')
    module = ""
    class_method = test_id
    for i, part in enumerate(parts):
        if part and part[0].isupper():
            module = parts[i - 1] if i > 0 else ""
            class_method = '.'.join(parts[i:])
            break

    left = f" {module} " if module else " "
    center = f" {class_method} "
    right = f" {label} "

    content_len = 2 + len(left) + len(center) + len(right) + 2
    remaining = max(width - content_len, 6)
    d1 = remaining // 4
    d2 = remaining - d1 - 2  # push FAIL toward right end
    d3 = 2

    result = Text()
    result.append(dash * 2, style=f"dim {style}")
    result.append(left, style=f"dim {style}")
    result.append(dash * d1, style=f"dim {style}")
    result.append(center, style=f"bold {style}")
    result.append(dash * d2, style=f"dim {style}")
    result.append(right, style=f"bold {style}")
    result.append(dash * d3, style=f"dim {style}")
    return result


class RichTestResult(unittest.TestResult):
    def __init__(self, console, buffer: bool, verbose=False):
        super().__init__()
        self.console = console
        self.verbose = verbose
        self._glyphs = _resolve_glyphs(console)
        self._original_handler_streams = {}
        self._current_module = None
        self._current_module_path = None
        self._dot_count = 0
        self._line_col = 0
        self._tests_done = 0
        self._total_tests = 0
        self._module_order = []
        self._uptodate_modules = {}
        self._next_order_idx = 0
        self._printed_uptodate = set()
        self._term_width = console.width or 80
        self._fd_captures = {}

    def _setupStdout(self):
        super()._setupStdout()
        if self.buffer:
            for handler in logging.root.handlers:
                if hasattr(handler, 'stream'):
                    if handler.stream is self._original_stdout:
                        self._original_handler_streams[id(handler)] = handler.stream
                        handler.stream = self._stdout_buffer
                    elif handler.stream is self._original_stderr:
                        self._original_handler_streams[id(handler)] = handler.stream
                        handler.stream = self._stderr_buffer
            # FD-level capture: redirect OS file descriptors 1/2 to temp files
            # so subprocess output doesn't leak to terminal
            self._stdout_fd_save = os.dup(1)
            self._stderr_fd_save = os.dup(2)
            self._stdout_fd_tmp = tempfile.TemporaryFile(buffering=0)
            self._stderr_fd_tmp = tempfile.TemporaryFile(buffering=0)
            os.dup2(self._stdout_fd_tmp.fileno(), 1)
            os.dup2(self._stderr_fd_tmp.fileno(), 2)

    def _safe(self, text):
        """Return text safe for self.console's encoding."""
        return _safe_str(text, getattr(self.console, "encoding", None))

    def _restoreStdout(self):
        if self.buffer:
            # Restore OS file descriptors before Python-level restore
            os.dup2(self._stdout_fd_save, 1)
            os.dup2(self._stderr_fd_save, 2)
            os.close(self._stdout_fd_save)
            os.close(self._stderr_fd_save)
            self._stdout_fd_tmp.close()
            self._stderr_fd_tmp.close()
            for handler in logging.root.handlers:
                if id(handler) in self._original_handler_streams:
                    handler.stream = self._original_handler_streams[id(handler)]
            self._original_handler_streams.clear()
            if self._mirrorOutput:
                for buf, orig in (
                    (self._stdout_buffer, self._original_stdout),
                    (self._stderr_buffer, self._original_stderr),
                ):
                    text = buf.getvalue()
                    encoding = getattr(orig, "encoding", None)
                    if text and encoding:
                        safe = _safe_str(text, encoding)
                        if safe != text:
                            buf.seek(0)
                            buf.truncate()
                            buf.write(safe)
        try:
            super()._restoreStdout()
        finally:
            if self.buffer:
                sys.stdout = self._original_stdout
                sys.stderr = self._original_stderr
                self._stdout_buffer.seek(0)
                self._stdout_buffer.truncate()
                self._stderr_buffer.seek(0)
                self._stderr_buffer.truncate()

    def _module_path(self, module_name):
        """Get relative file path for a module."""
        mod = sys.modules.get(module_name)
        if mod and hasattr(mod, '__file__') and mod.__file__:
            rel = os.path.relpath(mod.__file__)
            if not rel.startswith('..'):
                return rel
        return module_name

    _PCT_WIDTH = 7  # width of " [NNN%]"

    def _add_dot(self, test, char, style):
        module = test.__module__
        if module != self._current_module:
            self._flush_dots()
            self._print_uptodate_before(module)
            self._current_module = module
            self._current_module_path = self._safe(self._module_path(module))
            self._dot_count = 0
            self._line_col = len(self._current_module_path) + 1
            self.console.print(Text(self._current_module_path + " ", style="dim"), end="")
            self.console.file.flush()
        pct_reserve = self._PCT_WIDTH if self._total_tests > 0 else 0
        if self._line_col + 1 + pct_reserve > self._term_width:
            self.console.print()
            self._line_col = 0
        self.console.print(Text(char, style=style), end="")
        self.console.file.flush()
        self._dot_count += 1
        self._line_col += 1
        self._tests_done += 1

    def _flush_dots(self):
        if self._dot_count > 0:
            if self._total_tests > 0:
                pct = int(self._tests_done / self._total_tests * 100)
                pct_str = f" [{pct:3d}%]"
                padding = max(self._term_width - self._line_col - len(pct_str), 0)
                self.console.print(Text(" " * padding + pct_str))
            else:
                self.console.print()
            self._dot_count = 0

    def _print_uptodate_before(self, module):
        """Print up-to-date modules that come before `module` in execution order."""
        while self._next_order_idx < len(self._module_order):
            m = self._module_order[self._next_order_idx]
            self._next_order_idx += 1
            if m in self._uptodate_modules and m not in self._printed_uptodate:
                self._print_uptodate_line(m)
            if m == module:
                break

    def _print_uptodate_line(self, module):
        """Print a single up-to-date module line with progress percentage."""
        count = self._uptodate_modules[module]
        self._tests_done += count
        self._printed_uptodate.add(module)
        path = self._safe(self._module_path(module))
        uptodate_glyph = self._glyphs["uptodate"]
        if self.verbose:
            self.console.print(
                Text(f"{uptodate_glyph} ", style="yellow")
                .append(path)
                .append(f" ({count} up-to-date)", style="yellow")
            )
        else:
            line = Text(path + " ", style="dim")
            line.append(f"{uptodate_glyph} {count} up-to-date", style="yellow")
            if self._total_tests > 0:
                pct = int(self._tests_done / self._total_tests * 100)
                pct_str = f" [{pct:3d}%]"
            else:
                pct_str = ""
            padding = max(self._term_width - line.cell_len - len(pct_str), 1)
            line.append(" " * padding + pct_str)
            self.console.print(line)

    def _flush_remaining_uptodate(self):
        """Print any up-to-date modules not yet printed."""
        while self._next_order_idx < len(self._module_order):
            m = self._module_order[self._next_order_idx]
            self._next_order_idx += 1
            if m in self._uptodate_modules and m not in self._printed_uptodate:
                self._print_uptodate_line(m)
        for m in self._uptodate_modules:
            if m not in self._printed_uptodate:
                self._print_uptodate_line(m)

    def _check_module_verbose(self, test):
        """In verbose mode, print up-to-date modules before a new module starts."""
        module = test.__module__
        if module != self._current_module:
            self._print_uptodate_before(module)
            self._current_module = module
        self._tests_done += 1

    def _save_fd_output(self, test):
        if not self.buffer:
            return
        self._stdout_fd_tmp.seek(0)
        stdout = self._stdout_fd_tmp.read().decode('utf-8', errors='replace')
        self._stderr_fd_tmp.seek(0)
        stderr = self._stderr_fd_tmp.read().decode('utf-8', errors='replace')
        if stdout or stderr:
            self._fd_captures[test.id()] = (stdout, stderr)

    def _print_fd_captures(self, test):
        captures = self._fd_captures.get(test.id())
        if not captures:
            return
        stdout, stderr = captures
        if stdout:
            self.console.print(Panel(
                Text(self._safe(stdout.rstrip('\n'))),
                title="Captured stdout (fd)",
                border_style="dim",
            ))
        if stderr:
            self.console.print(Panel(
                Text(self._safe(stderr.rstrip('\n'))),
                title="Captured stderr (fd)",
                border_style="dim red",
            ))

    def addSuccess(self, test):
        super().addSuccess(test)
        if self.verbose:
            self._check_module_verbose(test)
            mark = self._glyphs["pass_mark"]
            self.console.print(
                Text.assemble((mark, "green"), f" {self._safe(test.id())}")
            )
        else:
            self._add_dot(test, ".", "green")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._save_fd_output(test)
        if self.verbose:
            self._check_module_verbose(test)
            mark = self._glyphs["fail_mark"]
            self.console.print(
                Text.assemble((mark, "bold red"), f" {self._safe(test.id())}")
            )
        else:
            self._add_dot(test, "F", "bold red")

    def addError(self, test, err):
        super().addError(test, err)
        self._save_fd_output(test)
        if self.verbose:
            self._check_module_verbose(test)
            mark = self._glyphs["fail_mark"]
            self.console.print(
                Text.assemble((mark, "bold red"), f" {self._safe(test.id())}")
            )
        else:
            self._add_dot(test, "E", "bold red")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if self.verbose:
            self._check_module_verbose(test)
            safe_id = self._safe(test.id())
            safe_reason = self._safe(str(reason))
            self.console.print(
                Text.assemble(("SKIP", "yellow"), f" {safe_id}: {safe_reason}")
            )
        else:
            self._add_dot(test, "s", "yellow")

    def printErrors(self):
        if not self.errors and not self.failures:
            return
        width = self.console.width or 80
        dash = self._glyphs["dash"]
        self.console.print()
        for test, err in self.errors:
            safe_id = self._safe(test.id())
            self.console.print(_test_header(safe_id, "ERROR", width, dash=dash))
            cleaned = self._safe(_clean_traceback(err))
            self.console.print(_colorize_diff(cleaned, verbose=self.verbose))
            self._print_fd_captures(test)
        for test, err in self.failures:
            safe_id = self._safe(test.id())
            self.console.print(_test_header(safe_id, "FAIL", width, dash=dash))
            cleaned = self._safe(_clean_traceback(err))
            self.console.print(_colorize_diff(cleaned, verbose=self.verbose))
            self._print_fd_captures(test)
        if len(self.errors) + len(self.failures) > 1:
            self.console.print()
            label = " SHORT TEST SUMMARY "
            remaining = max(width - len(label), 4)
            left_dashes = remaining // 2
            right_dashes = remaining - left_dashes
            header = Text(dash * left_dashes, style="dim")
            header.append(label, style="bold")
            header.append(dash * right_dashes, style="dim")
            self.console.print(header)
            n = 0
            for test, err in self.errors:
                n += 1
                exc_line = self._safe(err.strip().splitlines()[-1])
                self.console.print(Text(f"({n}) ", style="dim") + Text(self._safe(test.id())))
                self.console.print(_colorize_exc_line(exc_line))
            for test, err in self.failures:
                n += 1
                exc_line = self._safe(err.strip().splitlines()[-1])
                self.console.print(Text(f"({n}) ", style="dim") + Text(self._safe(test.id())))
                self.console.print(_colorize_exc_line(exc_line))


class RichTestRunner:
    def __init__(self, failfast=False, buffer=False, uptodate_modules=None, verbose=False, module_order=None):
        self.failfast = failfast
        self.buffer = buffer
        self.verbose = verbose
        self.uptodate_modules = uptodate_modules or {}
        self.module_order = module_order or []
        # Dup stdout fd so console output bypasses fd-level capture (dup2 won't affect this fd)
        console_fd = os.dup(sys.__stdout__.fileno())
        self.console = Console(
            file=os.fdopen(console_fd, 'w', encoding='utf-8', errors='replace')
        )

    def run(self, suite):
        result = RichTestResult(self.console, self.buffer, verbose=self.verbose)
        result.failfast = self.failfast
        result.buffer = self.buffer
        result._module_order = self.module_order
        result._uptodate_modules = self.uptodate_modules

        uptodate_total = sum(self.uptodate_modules.values()) if self.uptodate_modules else 0
        result._total_tests = suite.countTestCases() + uptodate_total
        start_time = time.time()
        suite.run(result)
        stop_time = time.time()

        time_taken = stop_time - start_time
        result._flush_dots()
        result._flush_remaining_uptodate()
        result.printErrors()

        uptodate_total = sum(self.uptodate_modules.values()) if self.uptodate_modules else 0
        passed = result.testsRun - len(result.failures) - len(result.errors) - len(result.skipped)
        ok = result.wasSuccessful()
        dash_style = "bold green" if ok else "bold red"

        parts = []
        if result.failures:
            parts.append((f"{len(result.failures)} failed", "red"))
        if result.errors:
            parts.append((f"{len(result.errors)} errors", "bold red"))
        if passed:
            parts.append((f"{passed} passed", "bold green"))
        if uptodate_total:
            parts.append((f"{uptodate_total} up-to-date", "cyan"))

        center = Text()
        for i, (text, style) in enumerate(parts):
            if i > 0:
                center.append(", ")
            center.append(text, style=style)
        center.append(f" in {time_taken:.3f}s")

        width = self.console.width or 80
        content_len = len(center.plain) + 2  # spaces around center
        remaining = max(width - content_len, 4)
        left = remaining // 2
        right = remaining - left

        dash = result._glyphs["dash"]
        line = Text()
        line.append(dash * left, style=dash_style)
        line.append(" ")
        line.append_text(center)
        line.append(" ")
        line.append(dash * right, style=dash_style)
        self.console.print(Text("\n").append_text(line))

        return result
