#!/usr/bin/env python3
"""Interactive configuration manager for confess.

Invoked through:

    confess config

Shows all config*.json files in the project directory, lets the user pick one,
and opens it in their editor. New configs can be created from sample-config.json.
Uses the same single-page ANSI dashboard logging style as src/main.py.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


class _ConfigDashboard:
    """Single-page live terminal dashboard matching src/main.py's style."""

    _RESET = "\033[0m"
    _BOLD = "\033[1m"
    _DIM = "\033[2m"
    _CYAN = "\033[36m"
    _GREEN = "\033[32m"
    _YELLOW = "\033[33m"
    _RED = "\033[31m"

    def __init__(self, max_events: int = 6):
        self.stream = sys.stdout
        term = os.environ.get("TERM", "")
        self.enabled = self.stream.isatty() and term.lower() != "dumb"
        self.max_events = max_events
        self._screen_initialized = False

        self.phase = "Menu"
        self.footer = ""
        self.directory: Path | None = None
        self.configs: list[Path] = []
        self.events: deque[tuple[str, str, str]] = deque(maxlen=max_events)

    def _color(self, text: str, *codes: str) -> str:
        if not self.enabled or not codes:
            return text
        return "".join(codes) + text + self._RESET

    @staticmethod
    def _clip(text: str, width: int) -> str:
        if width <= 0:
            return ""
        if len(text) <= width:
            return text
        if width <= 1:
            return text[:width]
        return text[: width - 1] + "…"

    def _status_color(self, status: str) -> tuple[str, ...]:
        lowered = status.casefold()
        if any(k in lowered for k in ("saved", "created", "ready", "ok", "valid")):
            return (self._GREEN,)
        if any(k in lowered for k in ("fail", "error", "invalid", "missing")):
            return (self._RED,)
        if any(k in lowered for k in ("edit", "creat", "remov", "confirm", "warn")):
            return (self._YELLOW,)
        return ()

    def set_context(self, directory: Path, configs: list[Path]) -> None:
        self.directory = directory
        self.configs = list(configs)

    def set_phase(self, phase: str, footer: str = "") -> None:
        self.phase = phase
        self.footer = footer

    def reset_screen(self) -> None:
        """Force a full clear on the next render (e.g. after returning from an editor)."""
        self._screen_initialized = False

    def log(self, level: str, message: str, render: bool = False) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        lvl = level.upper()
        clean = " ".join(str(message).splitlines())
        self.events.append((ts, lvl, clean))
        if not self.enabled:
            print(f"{ts} - {lvl} - {clean}")
        elif render:
            self.render()

    def info(self, message: str, render: bool = False) -> None:
        self.log("INFO", message, render=render)

    def warning(self, message: str, render: bool = False) -> None:
        self.log("WARNING", message, render=render)

    def error(self, message: str, render: bool = False) -> None:
        self.log("ERROR", message, render=render)

    def render(self) -> None:
        if not self.enabled:
            return

        size = shutil.get_terminal_size((100, 24))
        width = max(40, size.columns)
        max_rows = max(12, size.lines - 1)
        rule_width = min(width, 100)
        rule = self._color("─" * rule_width, self._DIM)

        lines: list[str] = []

        title = "Conflict of Nations Config Manager"
        phase_text = f"Status: {self.phase}"
        gap = max(2, rule_width - len(title) - len(phase_text))
        header = (
            self._color(title, self._BOLD, self._CYAN)
            + (" " * gap)
            + self._color(phase_text, *self._status_color(self.phase))
        )
        lines.append(header)
        lines.append(rule)

        if self.directory is not None:
            meta = f"Config Dir: {self.directory}  |  Files: {len(self.configs)}"
            lines.append(self._clip(meta, width))

        lines.append("")
        lines.append(self._color("Configs", self._BOLD))
        if not self.configs:
            lines.append(self._color("  No config*.json files found.", self._DIM))
        else:
            lines.append(
                self._color(
                    self._clip(
                        f"  {'#':<3} {'File':<22} {'Role':<6} {'Join':<5} "
                        f"{'User':<14} {'Target':<24} Country",
                        width,
                    ),
                    self._DIM,
                )
            )
            for index, path in enumerate(self.configs, 1):
                role = "Main" if path.name == "config.json" else "Join"
                info = config_summary(path)
                if info["valid"]:
                    join_text = f"{info['auto_join']:<5}"
                    join_color = (self._GREEN,) if info["auto_join"] == "on" else (self._DIM,)
                    prefix = (
                        f"  {index:<3} "
                        f"{self._clip(path.name, 22):<22} "
                        f"{role:<6} "
                    )
                    middle = (
                        f"{self._clip(info['user'], 14):<14} "
                        f"{self._clip(info['target'], 24):<24} "
                    )
                    avail = max(6, width - len(prefix) - len(join_text) - len(middle))
                    country = self._clip(info["country"], avail)
                    lines.append(
                        prefix
                        + self._color(join_text, *join_color)
                        + middle
                        + country
                    )
                else:
                    prefix = f"  {index:<3} {self._clip(path.name, 22):<22} {role:<6} "
                    err_text = self._clip(
                        f"(invalid JSON: {info['error']})",
                        max(10, width - len(prefix)),
                    )
                    lines.append(prefix + self._color(err_text, self._RED))

        # Menu commands kept compact in the same layout style.
        lines.append("")
        lines.append(self._color("Actions", self._BOLD))
        lines.append(
            self._color("  [#]", self._CYAN)
            + " Edit config   "
            + self._color("[a]", self._CYAN)
            + " Add new   "
            + self._color("[d]", self._CYAN)
            + " Remove   "
            + self._color("[q]", self._CYAN)
            + " Quit"
        )

        # Keep recent log strictly within remaining rows of a single page.
        reserved_bottom = 2 if self.footer else 0
        remaining_rows = max(0, max_rows - len(lines) - reserved_bottom - 2)
        visible_events = (
            list(self.events)[-min(len(self.events), remaining_rows):]
            if remaining_rows > 0
            else []
        )

        if visible_events:
            lines.append("")
            lines.append(self._color("Recent Log", self._BOLD))
            for ts, level, msg in visible_events:
                lvl_color: tuple[str, ...] = ()
                if level in ("ERROR", "CRITICAL"):
                    lvl_color = (self._RED,)
                elif level == "WARNING":
                    lvl_color = (self._YELLOW,)
                elif level == "INFO":
                    lvl_color = (self._CYAN,)
                lvl_label = "WARN" if level == "WARNING" else level[:5]
                prefix = f"  {ts} {lvl_label:<5} "
                body = self._clip(msg, max(10, width - len(prefix)))
                lines.append(
                    self._color(f"  {ts} ", self._DIM)
                    + self._color(f"{lvl_label:<5}", *lvl_color)
                    + " "
                    + body
                )

        if self.footer:
            lines.append("")
            lines.append(self._color(self._clip(self.footer, width), self._DIM))

        prefix_ctrl = "\033[H" if self._screen_initialized else "\033[2J\033[H"
        self._screen_initialized = True
        frame = prefix_ctrl + "\n".join(line + "\033[K" for line in lines) + "\n\033[J"
        self.stream.write(frame)
        self.stream.flush()


def config_directory() -> Path:
    override = os.environ.get("CONFESS_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    return APP_DIR


def discover_configs(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    files = [p for p in directory.glob("config*.json") if p.is_file()]
    files.sort(key=lambda p: (p.name != "config.json", p.name.lower()))
    return files


def config_summary(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"valid": False, "error": str(exc)}
    if not isinstance(data, dict):
        return {"valid": False, "error": "top-level JSON is not an object"}

    criteria = data.get("search_criteria")
    if not isinstance(criteria, dict):
        criteria = {}

    user = data.get("username") or criteria.get("authUserID") or "?"
    target = criteria.get("target_title") or "?"
    country = data.get("target_country", "")
    if isinstance(country, list):
        country = ", ".join(str(item) for item in country)

    return {
        "valid": True,
        "user": str(user),
        "target": str(target),
        "country": str(country),
        "auto_join": "on" if data.get("auto_join") else "off",
    }


def truncate(text: str, width: int) -> str:
    return _ConfigDashboard._clip(text, width)


def clear_screen() -> None:
    if sys.stdout.isatty():
        print("\033[2J\033[H", end="")


def print_plain_menu(directory: Path, configs: list[Path]) -> None:
    print("Conflict of Nations Config Manager")
    print("-" * 78)
    print(f"Config Dir: {directory}  |  Files: {len(configs)}")
    print()
    if not configs:
        print("  No config*.json files found.")
    else:
        print(
            f"  {'#':<3} {'File':<22} {'Role':<6} {'Join':<5} "
            f"{'User':<14} {'Target':<24} Country"
        )
        print("  " + "-" * 76)
        for index, path in enumerate(configs, 1):
            role = "Main" if path.name == "config.json" else "Join"
            info = config_summary(path)
            if info["valid"]:
                print(
                    f"  {index:<3} {truncate(path.name, 22):<22} {role:<6} "
                    f"{info['auto_join']:<5} {truncate(info['user'], 14):<14} "
                    f"{truncate(info['target'], 24):<24} "
                    f"{truncate(info['country'], 20)}"
                )
            else:
                print(
                    f"  {index:<3} {truncate(path.name, 22):<22} {role:<6} "
                    f"(invalid JSON: {info['error']})"
                )
    print()
    print("Actions: [#] Edit config   [a] Add new   [d] Remove   [q] Quit")
    print()


def find_editor() -> list[str] | None:
    candidates: list[str] = []
    for var in ("VISUAL", "EDITOR"):
        value = os.environ.get(var)
        if value:
            candidates.append(value)
    candidates.extend(["nano", "vim", "vi"])

    for candidate in candidates:
        try:
            parts = shlex.split(candidate)
        except ValueError:
            continue
        if parts and shutil.which(parts[0]):
            return parts
    return None


def edit_config(path: Path, ui: _ConfigDashboard | None = None) -> None:
    dashboard = ui or _ConfigDashboard()
    editor = find_editor()
    if not editor:
        dashboard.set_phase("Error", footer="No text editor found (install nano/vim or set $EDITOR).")
        dashboard.error("No text editor found. Install nano/vim or set $EDITOR.", render=True)
        return

    try:
        original = path.read_bytes()
    except OSError as exc:
        dashboard.set_phase("Error", footer=f"Could not read {path.name}.")
        dashboard.error(f"Could not read {path}: {exc}", render=True)
        return

    while True:
        dashboard.set_phase("Editing", footer=f"Opening {path.name} with {' '.join(editor)}...")
        dashboard.info(f"Opening {path.name} with {' '.join(editor)}", render=True)
        try:
            result = subprocess.run([*editor, str(path)], check=False)
        except OSError as exc:
            dashboard.reset_screen()
            dashboard.set_phase("Error", footer=f"Could not launch editor for {path.name}.")
            dashboard.error(f"Could not launch editor: {exc}", render=True)
            return

        dashboard.reset_screen()
        if result.returncode != 0:
            dashboard.warning(f"Editor exited with status {result.returncode} for {path.name}.")

        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("top-level JSON must be an object")
        except Exception as exc:
            dashboard.set_phase("Invalid JSON", footer=f"Validation failed for {path.name}.")
            dashboard.error(f"Invalid JSON in {path.name}: {exc}", render=True)
            try:
                answer = input("Edit again? [Y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return
            if answer in ("", "y", "yes"):
                continue
            try:
                answer = input("Restore previous contents? [Y/n]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = "y"
            if answer in ("", "y", "yes"):
                path.write_bytes(original)
                dashboard.warning(f"Restored previous contents of {path.name}.", render=True)
            else:
                dashboard.warning(f"Kept invalid file {path.name} as-is.", render=True)
            return

        dashboard.set_phase("Saved", footer=f"{path.name} saved (valid JSON).")
        dashboard.info(f"Saved {path.name}: valid JSON.", render=True)
        return


def default_new_name(directory: Path) -> str:
    index = 2
    while (directory / f"config-{index}.json").exists():
        index += 1
    return f"config-{index}.json"


def create_new_config(directory: Path, ui: _ConfigDashboard | None = None) -> None:
    dashboard = ui or _ConfigDashboard()
    default = default_new_name(directory)
    dashboard.set_phase("Creating", footer=f"Enter new config name (default: {default}).")
    dashboard.render()
    try:
        name = input(f"New config file name [{default}]: ").strip() or default
    except (EOFError, KeyboardInterrupt):
        return

    if not name.endswith(".json"):
        dashboard.error("Config name must end with .json.", render=True)
        return
    if os.path.basename(name) != name or "/" in name or "\\" in name:
        dashboard.error("Config name must not contain directory separators.", render=True)
        return
    if not name.startswith("config"):
        dashboard.error("Config name must start with 'config' for auto-discovery.", render=True)
        return

    target = directory / name
    if target.exists():
        dashboard.warning(f"{name} already exists.", render=True)
        return

    sample = APP_DIR / "sample-config.json"
    try:
        if sample.exists():
            shutil.copyfile(sample, target)
        else:
            fallback = {
                "base_url": "https://www.conflictnations.com/index.php",
                "request_timeout": 30,
                "search_interval": 1,
                "status_log_interval": 30,
                "proxy": "",
                "ip_check": True,
                "ip_check_confirm": True,
                "auto_join": False,
                "target_country": "United States",
                "join_password": "",
                "headers": {
                    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "user-agent": "Mozilla/5.0...",
                    "x-requested-with": "XMLHttpRequest",
                },
                "search_criteria": {
                    "target_title": "WORLD WAR 3 (4X SPEED)",
                    "min_open_slots": 64,
                    "numEntriesPerPage": "100",
                    "lang": "en",
                    "isFilterSearch": "true",
                    "search": "WORLD WAR 3 (4X SPEED)",
                    "global": "1",
                    "authTimestamp": "YOUR_UBER_AUTH_TSTAMP",
                    "authUserID": "YOUR_USER_ID",
                    "authHash": "YOUR_UBER_AUTH_HASH",
                    "gameAuth": "YOUR_CLIENT_AUTH",
                    "gameAuthTimestamp": "YOUR_CLIENT_AUTH_TSTAMP",
                },
                "pages": ["1", "2", "3", "4"],
            }
            target.write_text(json.dumps(fallback, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        dashboard.error(f"Could not create {target}: {exc}", render=True)
        return

    dashboard.info(f"Created {name} from sample-config.json")
    dashboard.set_context(directory, discover_configs(directory))
    edit_config(target, ui=dashboard)


def remove_config(directory: Path, ui: _ConfigDashboard | None = None) -> None:
    dashboard = ui or _ConfigDashboard()
    configs = discover_configs(directory)
    if not configs:
        dashboard.warning("No config files to remove.", render=True)
        return

    dashboard.set_phase("Removing", footer="Select a config number to delete, or Enter to cancel.")
    dashboard.render()
    try:
        choice = input("Number of config to remove (Enter to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        return
    if not choice:
        return
    if not choice.isdigit() or not (1 <= int(choice) <= len(configs)):
        dashboard.error(f"Invalid selection: {choice!r}", render=True)
        return

    target = configs[int(choice) - 1]
    if target.name == "config.json":
        dashboard.warning("config.json is the MAIN config; confess will not start without it.")
    dashboard.set_phase("Confirm", footer=f"Confirm deletion of {target.name} ({target}).")
    dashboard.render()
    try:
        answer = input(f"Remove {target.name}? This cannot be undone. [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return
    if answer not in ("y", "yes"):
        dashboard.info(f"Cancelled removal of {target.name}.", render=True)
        return

    try:
        target.unlink()
    except OSError as exc:
        dashboard.error(f"Could not remove {target.name}: {exc}", render=True)
        return

    dashboard.info(f"Removed {target.name}.")
    dashboard.set_context(directory, discover_configs(directory))
    dashboard.set_phase("Menu", footer=f"Removed {target.name}.")
    dashboard.render()


def run_menu(directory: Path, ui: _ConfigDashboard | None = None) -> None:
    dashboard = ui or _ConfigDashboard()
    directory.mkdir(parents=True, exist_ok=True)
    dashboard.info(f"Loaded config directory {directory}")

    while True:
        configs = discover_configs(directory)
        dashboard.set_context(directory, configs)
        dashboard.set_phase("Menu", footer="Enter a config number, a (add), d (remove), or q (quit).")
        if dashboard.enabled:
            dashboard.render()
        else:
            print_plain_menu(directory, configs)

        try:
            choice = input("Select: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return

        if choice in ("q", "quit", "exit"):
            dashboard.set_phase("Closed", footer="Goodbye!")
            dashboard.render()
            return
        if choice in ("a", "add", "n", "new"):
            create_new_config(directory, ui=dashboard)
            continue
        if choice in ("d", "del", "delete", "remove", "r"):
            remove_config(directory, ui=dashboard)
            continue
        if choice.isdigit():
            index = int(choice)
            if 1 <= index <= len(configs):
                edit_config(configs[index - 1], ui=dashboard)
            else:
                dashboard.warning(f"Invalid selection: {choice}")
        elif choice:
            dashboard.warning(f"Unknown option: {choice}")


def main(argv: list[str]) -> int:
    directory = config_directory()
    dashboard = _ConfigDashboard()

    if argv:
        target = Path(argv[0]).expanduser()
        if not target.is_absolute():
            target = directory / target
        if not target.is_file():
            print(f"Config file not found: {target}", file=sys.stderr)
            return 1
        dashboard.set_context(target.parent, discover_configs(target.parent))
        edit_config(target, ui=dashboard)
        return 0

    try:
        run_menu(directory, ui=dashboard)
    except KeyboardInterrupt:
        dashboard.set_phase("Interrupted", footer="Interrupted by user. Goodbye!")
        dashboard.render()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
