#!/usr/bin/env python3
"""Interactive configuration manager for confess.

Invoked through:

    confess config

Shows all config*.json files in the project directory, lets the user pick one,
and opens it in their editor. New configs can be created from sample-config.json.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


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
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[: width - 1] + "~"


def clear_screen() -> None:
    if sys.stdout.isatty():
        print("\033[2J\033[H", end="")


def print_menu(directory: Path, configs: list[Path]) -> None:
    clear_screen()
    print("=" * 78)
    print(" confess - configuration manager")
    print("=" * 78)
    print(f" Config directory: {directory}")
    print()
    if not configs:
        print(" No config*.json files found.")
    else:
        print(
            f" {'#':<3} {'File':<24} {'Role':<6} {'Join':<4} "
            f"{'User':<14} {'Target':<26} Country"
        )
        print("-" * 78)
        for index, path in enumerate(configs, 1):
            role = "main" if path.name == "config.json" else "joiner"
            info = config_summary(path)
            if info["valid"]:
                print(
                    f" {index:<3} {truncate(path.name, 24):<24} {role:<6} "
                    f"{info['auto_join']:<4} {truncate(info['user'], 14):<14} "
                    f"{truncate(info['target'], 26):<26} "
                    f"{truncate(info['country'], 20)}"
                )
            else:
                print(
                    f" {index:<3} {truncate(path.name, 24):<24} {role:<6} "
                    f"(invalid JSON: {info['error']})"
                )
    print()
    print(" Enter a number to edit a config")
    print(" a  Add a new config from sample-config.json")
    print(" d  Remove a config file")
    print(" q  Quit")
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


def edit_config(path: Path) -> None:
    editor = find_editor()
    if not editor:
        print()
        print(" No text editor found.")
        print(" Install nano/vim or set $EDITOR, then try again.")
        print("   Termux: pkg install nano")
        return

    try:
        original = path.read_bytes()
    except OSError as exc:
        print(f" Could not read {path}: {exc}")
        return

    while True:
        print()
        print(f" Opening {path.name} with {' '.join(editor)} ...")
        print(" Save your changes and exit the editor when done.")
        try:
            result = subprocess.run([*editor, str(path)], check=False)
        except OSError as exc:
            print(f" Could not launch editor: {exc}")
            return
        if result.returncode != 0:
            print(f" Editor exited with status {result.returncode}.")

        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text)
            if not isinstance(data, dict):
                raise ValueError("top-level JSON must be an object")
        except Exception as exc:
            print(f" Invalid JSON in {path.name}: {exc}")
            try:
                answer = input(" Edit again? [Y/n] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return
            if answer in ("", "y", "yes"):
                continue
            try:
                answer = input(" Restore previous contents? [Y/n] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                answer = "y"
            if answer in ("", "y", "yes"):
                path.write_bytes(original)
                print(" Restored previous contents.")
            else:
                print(" Kept the invalid file as-is.")
            return

        print(f" Saved {path.name}: valid JSON.")
        return


def default_new_name(directory: Path) -> str:
    index = 2
    while (directory / f"config-{index}.json").exists():
        index += 1
    return f"config-{index}.json"


def create_new_config(directory: Path) -> None:
    default = default_new_name(directory)
    print()
    try:
        name = input(f" New config file name [{default}]: ").strip() or default
    except (EOFError, KeyboardInterrupt):
        print()
        return

    if not name.endswith(".json"):
        print(" Name must end with .json.")
        return
    if os.path.basename(name) != name or "/" in name or "\\" in name:
        print(" Name must not contain directory separators.")
        return
    if not name.startswith("config"):
        print(" Name must start with 'config' so it is discovered automatically.")
        return

    target = directory / name
    if target.exists():
        print(f" {name} already exists.")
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
        print(f" Could not create {target}: {exc}")
        return

    print(f" Created {name} from sample-config.json")
    edit_config(target)


def remove_config(directory: Path) -> None:
    configs = discover_configs(directory)
    if not configs:
        print("\n No config files to remove.")
        return

    print()
    try:
        choice = input(" Number of config to remove (Enter to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if not choice:
        return
    if not choice.isdigit() or not (1 <= int(choice) <= len(configs)):
        print(" Invalid selection.")
        return

    target = configs[int(choice) - 1]
    print(f"\n Selected: {target.name} ({target})")
    if target.name == "config.json":
        print(" Warning: this is the MAIN config. 'confess' will not start without it.")
    try:
        answer = input(f" Remove {target.name}? This cannot be undone. [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if answer not in ("y", "yes"):
        print(" Cancelled.")
        return

    try:
        target.unlink()
    except OSError as exc:
        print(f" Could not remove {target.name}: {exc}")
        return
    print(f" Removed {target.name}.")


def run_menu(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        configs = discover_configs(directory)
        print_menu(directory, configs)
        try:
            choice = input(" Select: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if choice in ("q", "quit", "exit"):
            return
        if choice in ("a", "add", "n", "new"):
            create_new_config(directory)
            continue
        if choice in ("d", "del", "delete", "remove", "r"):
            remove_config(directory)
            try:
                input("\n Press Enter to return to the menu...")
            except (EOFError, KeyboardInterrupt):
                print()
                return
            continue
        if choice.isdigit():
            index = int(choice)
            if 1 <= index <= len(configs):
                edit_config(configs[index - 1])
                try:
                    input("\n Press Enter to return to the menu...")
                except (EOFError, KeyboardInterrupt):
                    print()
                    return
            else:
                try:
                    input(" Invalid selection. Press Enter to continue...")
                except (EOFError, KeyboardInterrupt):
                    print()
                    return
        elif choice:
            try:
                input(" Unknown option. Press Enter to continue...")
            except (EOFError, KeyboardInterrupt):
                print()
                return


def main(argv: list[str]) -> int:
    directory = config_directory()

    if argv:
        target = Path(argv[0]).expanduser()
        if not target.is_absolute():
            target = directory / target
        if not target.is_file():
            print(f"Config file not found: {target}", file=sys.stderr)
            return 1
        edit_config(target)
        return 0

    try:
        run_menu(directory)
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
