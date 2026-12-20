"""Colour labels and preformatted values only at the point of display."""
import argparse
import atexit
from decimal import Decimal, InvalidOperation
import os
import re
import sys
import unicodedata


_COLORS = {
    "label": 96, "symbol": 96, "secondary": 93, "heading": 95,
    "info": 94, "success": 92, "warning": 93, "elevated": "38;5;208", "error": 91,
}
_MARKETS = {"spot": "info", "linear": "heading"}
_MARKET_NAMES = {"spot": "现货", "linear": "USDT 永续"}
_ACTIONS = {"buy": "买入", "sell": "卖出", "long": "看多", "short": "看空", "flat": "观望"}
_VALUES = {
    "price": 96, "quantity": 95, "amount": 93, "leverage": 94, "cost": 93,
    "risk": 91, "gain": 92, "bid": 92, "ask": 91, "neutral": 90,
}


def configure_output():
    """Keep Windows pipes consistent with UTF-8 output from the Node commands."""
    if os.name == "nt" and (sys.flags.ignore_environment or not os.environ.get("PYTHONIOENCODING")):
        for stream in (sys.stdout, sys.stderr):
            if (hasattr(stream, "reconfigure") and not stream.isatty()
                    and stream.encoding != "utf-8"):
                stream.reconfigure(encoding="utf-8", errors=stream.errors)


def _windows_vt(stream):
    """Enable ANSI processing on a Windows console, preserving the shell's other flags."""
    import ctypes
    import msvcrt

    try:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
        api = ctypes.windll.kernel32
        mode = ctypes.c_ulong()
        if not api.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        added = 0x0005 & ~mode.value
        if added:
            if not api.SetConsoleMode(handle, mode.value | added):
                return False

            @atexit.register
            def restore():
                if api.GetConsoleMode(handle, ctypes.byref(mode)):
                    api.SetConsoleMode(handle, mode.value & ~added)
        return True
    except (AttributeError, OSError, ValueError):
        return False


def colors_enabled(file=None):
    stream = sys.stdout if file is None else file
    force = os.environ.get("FORCE_COLOR")
    if os.environ.get("NO_COLOR") or force == "0":
        return False
    forced = force in ("1", "2", "3")
    if not forced and os.environ.get("TERM", "").lower() == "dumb":
        return False
    if not getattr(stream, "isatty", lambda: False)():
        return forced
    return os.name != "nt" or _windows_vt(stream) or forced


def paint(text, role="label", *, file=None):
    text = str(text)
    if not text or not colors_enabled(file):
        return text
    return f"\033[{_COLORS[role]}m{text}\033[0m"


def display_width(text):
    """Count terminal cells for our coloured Chinese labels and ASCII values."""
    plain = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1
               for ch in plain if not unicodedata.combining(ch))


def pad_cell(text, width, *, right=False):
    spaces = " " * (width - display_width(text))
    return spaces + text if right else text + spaces


def highlight(text, kind="amount"):
    """Emphasise an exact display string, including its unit when applicable."""
    text = str(text)
    if not text or not colors_enabled():
        return text
    if text in ("N/A", "—", "None") or kind == "neutral":
        return f"\033[90m{text}\033[0m"
    return f"\033[1;{_VALUES[kind]}m{text}\033[0m"


def signed_value(text, value):
    """Colour profit and loss by sign without reformatting or rounding the display value."""
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite() or not number:
        return highlight(text, "neutral")
    return highlight(text, "gain" if number > 0 else "risk")


def market_label(name, text=None):
    return paint(_MARKET_NAMES.get(name, name) if text is None else text, _MARKETS.get(name, "heading"))


def network_label(name):
    key = name.strip("[]").lower()
    label = {"mainnet": "主网", "demo": "Demo 模拟盘"}.get(key, name)
    if name.startswith("[") and name.endswith("]"):
        label = f"[{label}]"
    return paint(label, "warning" if key == "mainnet" else "info")


def action_text(value):
    return _ACTIONS.get(value.lower(), value)


def action_label(value, text=None):
    action = value.lower()
    text = action_text(value) if text is None else text
    if action in ("buy", "long"):
        return paint(text, "success")
    if action in ("sell", "short"):
        return paint(text, "error")
    return paint(text, "secondary")


def error_text(exc):
    """Translate API and calculator diagnostics without modifying their wire format."""
    from scripts.cli_errors import describe
    return describe(exc)


class _HelpFormatter(argparse.HelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, "用法  " if prefix is None else prefix)

    def _format_action(self, action):
        # The group heading already names the command list.
        text = super()._format_action(action)
        if isinstance(action, argparse._SubParsersAction):
            return text.partition("\n")[2]
        return text


def _argument_error(message):
    # argparse exposes English error strings, not structured exception codes.
    match = re.fullmatch(r"argument (.+?): (.+)", message)
    field, reason = match.groups() if match else ("", message)
    if match := re.fullmatch(r"invalid choice: (.+?) \(choose from (.+)\)", reason):
        choices = match[2].replace("'", "")
        return f"{field} 不接受 {match[1]}，可选值为 {choices}"
    if match := re.fullmatch(r"invalid (\w+) value: (.+)", reason):
        kind = {"int": "整数", "float": "数字"}.get(match[1], "有效值")
        return f"{field} 需要{kind}，收到 {match[2]}"
    if reason.startswith("not allowed with argument "):
        return f"{field} 不能与 {reason.removeprefix('not allowed with argument ')} 同用"
    for prefix, label in (("the following arguments are required: ", "缺少必填参数"),
                          ("unrecognized arguments: ", "无法识别的参数"),
                          ("one of the arguments ", "请指定其中一项")):
        if reason.startswith(prefix):
            return f"{label} {reason.removeprefix(prefix).removesuffix(' is required')}"
    if reason.startswith("expected ") or reason.startswith("ignored explicit argument"):
        return f"{field} 参数值缺失或格式错误"
    return f"{field} {reason}".strip()


class TerminalParser(argparse.ArgumentParser):
    """Apply colour after argparse wraps text, keeping help columns aligned."""

    def __init__(self, *args, **kwargs):
        configure_output()
        if sys.version_info >= (3, 14):
            kwargs["color"] = False  # Use the same policy on every supported Python version.
        kwargs.setdefault("formatter_class", _HelpFormatter)
        add_help = kwargs.pop("add_help", True)
        kwargs["add_help"] = False
        super().__init__(*args, **kwargs)
        self._positionals.title = "位置参数"
        self._optionals.title = "选项"
        if add_help:
            self.add_argument("-h", "--help", action="help", help="显示帮助并退出")

    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"参数错误  {_argument_error(message)}\n")

    def _print_message(self, message, file=None):
        stream = sys.stderr if file is None else file
        if message and colors_enabled(stream):
            def decorate(match):
                role = "error" if match["error"] else "heading" if match["heading"] else "label"
                return paint(match[0], role, file=stream)

            message = re.sub(
                r"(?m)^(?P<error>参数错误)|^(?P<heading>用法|[^ \n][^\n]*:$)"
                r"|(?<=^  )-[\w-]+(?:, --[\w-]+)?|(?<=^    )[a-z][\w-]*(?=  )",
                decorate, message)
        super()._print_message(message, stream)
