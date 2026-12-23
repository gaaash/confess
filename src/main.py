"""
Conflict of Nations Game Finder

Concurrent network I/O, game-server host reuse, adaptive search polling,
optional activation fast-path, and O(N + M) country lookup.

Author: gash
Version: 0.2.0
"""

import argparse
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
import hashlib
import json
import logging
import os
import random
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote
from typing import Optional, Tuple

import requests


@dataclass
class GameInfo:
    """Data class for storing game information."""
    game_id: str
    title: str
    open_slots: int

    def __str__(self) -> str:
        return f"Game ID: {self.game_id}, Title: {self.title}, Open Slots: {self.open_slots}"


@dataclass
class JoinResult:
    """Result of joining a game and selecting a country."""
    success: bool
    joined: bool = False
    player_id: int | None = None
    country: str | None = None
    message: str = ""
    host: str | None = None


class AccountLoggerAdapter(logging.LoggerAdapter):
    """Prefix log messages with the account's config file name."""

    def process(self, msg, kwargs):
        label = self.extra.get("label") if self.extra else None
        if label:
            msg = f"[{label}] {msg}"
        return msg, kwargs


class _DashboardLogHandler(logging.Handler):
    """Forward log records into the one-page terminal dashboard."""

    def __init__(self, dashboard: "_Dashboard"):
        super().__init__(level=logging.INFO)
        self.dashboard = dashboard

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        self.dashboard.add_event(record.levelname, message, render=True)


class _Dashboard:
    """Single-page live terminal dashboard (stdlib ANSI, no scrolling)."""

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
        self._lock = threading.Lock()
        self._screen_initialized = False

        self.phase = "Starting"
        self.footer = ""
        self.target_title = ""
        self.min_open_slots = 0
        self.page_count = 0
        self.search_interval = 0.0
        self.attempts = 0
        self.elapsed = 0.0
        self.found_game: GameInfo | None = None
        self.accounts: dict[str, dict] = {}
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

    def _format_target(self, target) -> str:
        if isinstance(target, (list, tuple)):
            return ", ".join(str(x) for x in target)
        return str(target)

    def set_search_info(
        self,
        target_title: str,
        min_open_slots: int,
        page_count: int,
        search_interval: float,
    ) -> None:
        with self._lock:
            self.target_title = target_title
            self.min_open_slots = min_open_slots
            self.page_count = page_count
            self.search_interval = search_interval
        self.render()

    def register_account(self, label: str, role: str, target) -> None:
        with self._lock:
            self.accounts[label] = {
                "label": label,
                "role": role,
                "ip": "-",
                "geo": "-",
                "target": self._format_target(target),
                "status": "Pending",
                "detail": "",
            }
        self.render()

    def update_account(self, label: str, do_render: bool = True, **fields) -> None:
        with self._lock:
            if label not in self.accounts:
                self.accounts[label] = {
                    "label": label,
                    "role": "Account",
                    "ip": "-",
                    "geo": "-",
                    "target": "-",
                    "status": "Pending",
                    "detail": "",
                }
            self.accounts[label].update(fields)
        if do_render:
            self.render()

    def set_phase(self, phase: str, footer: str = "") -> None:
        with self._lock:
            self.phase = phase
            self.footer = footer
        self.render()

    def set_search_progress(self, attempts: int, elapsed: float) -> None:
        with self._lock:
            self.attempts = attempts
            self.elapsed = elapsed
        self.render()

    def set_found_game(self, game: GameInfo) -> None:
        with self._lock:
            self.found_game = game
        self.render()

    def add_event(self, level: str, message: str, render: bool = False) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        clean = " ".join(str(message).splitlines())
        with self._lock:
            self.events.append((ts, level.upper(), clean))
        if render and self.enabled:
            self.render()

    def _status_color(self, status: str) -> tuple[str, ...]:
        lowered = status.casefold()
        if any(k in lowered for k in ("joined", "ready", "ok", "selected")):
            return (self._GREEN,)
        if any(k in lowered for k in ("fail", "error", "manual")):
            return (self._RED,)
        if any(k in lowered for k in ("checking", "joining", "selecting", "search", "wait")):
            return (self._YELLOW,)
        return ()

    def render(self) -> None:
        if not self.enabled:
            return

        size = shutil.get_terminal_size((100, 24))
        width = max(40, size.columns)
        max_rows = max(12, size.lines - 1)
        rule = self._color("─" * min(width, 100), self._DIM)

        with self._lock:
            lines: list[str] = []

            title = "Conflict of Nations Game Finder"
            phase_text = f"Status: {self.phase}"
            gap = max(2, min(width, 100) - len(title) - len(phase_text))
            header = self._color(title, self._BOLD, self._CYAN) + (" " * gap) + self._color(phase_text, *self._status_color(self.phase))
            lines.append(header)
            lines.append(rule)

            if self.target_title:
                meta = (
                    f"Target: {self.target_title}  |  Min Slots: {self.min_open_slots}  |  "
                    f"Pages: {self.page_count}  |  Interval: {self.search_interval:g}s"
                )
                lines.append(self._clip(meta, width))
            if self.attempts or self.elapsed:
                stats = f"Attempts: {self.attempts}  |  Elapsed: {self.elapsed:.0f}s"
                lines.append(self._clip(stats, width))

            if self.found_game is not None:
                lines.append("")
                g = self.found_game
                lines.append(self._color("Match Found", self._BOLD, self._GREEN))
                lines.append(
                    self._clip(
                        f"  Game ID: {g.game_id}  |  Title: {g.title}  |  Open Slots: {g.open_slots}",
                        width,
                    )
                )

            if self.accounts:
                lines.append("")
                lines.append(self._color("Accounts", self._BOLD))
                lines.append(
                    self._color(
                        self._clip(
                            f"  {'Config':<20} {'Role':<6} {'IP':<15} {'Geo':<12} {'Target':<18} Status",
                            width,
                        ),
                        self._DIM,
                    )
                )
                for acc in self.accounts.values():
                    status_raw = acc["status"]
                    if acc["detail"]:
                        status_raw = f"{status_raw} - {acc['detail']}"
                    row_prefix = (
                        f"  {self._clip(acc['label'], 20):<20} "
                        f"{self._clip(acc['role'], 6):<6} "
                        f"{self._clip(acc['ip'], 15):<15} "
                        f"{self._clip(acc['geo'], 12):<12} "
                        f"{self._clip(acc['target'], 18):<18} "
                    )
                    avail = max(8, width - len(row_prefix))
                    status_clipped = self._clip(status_raw, avail)
                    lines.append(row_prefix + self._color(status_clipped, *self._status_color(acc["status"])))

            # Keep events strictly within the remaining rows of a single page.
            reserved_bottom = 2 if self.footer else 0
            remaining_rows = max(0, max_rows - len(lines) - reserved_bottom - 2)
            visible_events = list(self.events)[-min(len(self.events), remaining_rows):] if remaining_rows > 0 else []

            if visible_events:
                lines.append("")
                lines.append(self._color("Recent Log  (full log: game_finder.log)", self._BOLD))
                for ts, level, msg in visible_events:
                    lvl_color = ()
                    if level == "ERROR" or level == "CRITICAL":
                        lvl_color = (self._RED,)
                    elif level == "WARNING":
                        lvl_color = (self._YELLOW,)
                    elif level == "INFO":
                        lvl_color = (self._CYAN,)
                    prefix = f"  {ts} {level:<5} "
                    body = self._clip(msg, max(10, width - len(prefix)))
                    lines.append(
                        self._color(f"  {ts} ", self._DIM)
                        + self._color(f"{level:<5}", *lvl_color)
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


def _configure_logging(dashboard: "_Dashboard | None" = None) -> None:
    """Configure shared logging once: always log to file; use dashboard on TTY."""
    root = logging.getLogger()
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    file_handler = logging.FileHandler('game_finder.log')
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    if dashboard is not None and dashboard.enabled:
        root.addHandler(_DashboardLogHandler(dashboard))
    else:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)


class _SearchStatusLine:
    """Render a single self-updating status line on the terminal."""

    def __init__(self, logger: logging.Logger, log_interval: float = 30.0):
        self.logger = logger
        self.stream = sys.stderr
        self.interactive = self.stream.isatty()
        self.log_interval = log_interval
        self.last_log_at = 0.0
        self.active = False
        self.width = 0

    def update(self, text: str) -> None:
        if self.interactive:
            padded = text.ljust(self.width)
            self.stream.write("\r" + padded)
            self.stream.flush()
            self.width = len(padded)
            self.active = True
            return

        now = time.monotonic()
        if (
            self.log_interval <= 0
            or self.last_log_at == 0.0
            or now - self.last_log_at >= self.log_interval
        ):
            self.logger.info(text)
            self.last_log_at = now

    def clear(self) -> None:
        if self.active:
            self.stream.write("\r" + " " * self.width + "\r")
            self.stream.flush()
            self.active = False
            self.width = 0


class ConflictNationsGameFinder:
    API_KEY = "ingameCon"
    API_VERSION = "20141208"
    SOURCE = "browser-desktop"
    CLIENT_VERSION = 385
    CLIENT_NAME = "con-client"

    API_RESULT_MESSAGES = {
        -17: "Session expired. Copy fresh authentication values from a logged-in browser session.",
        -18: "Authentication failed. Check authHash/authTimestamp and authUserID.",
        -28: "Joining game failed.",
        -39: "Game is full.",
        -45: "Incorrect game password.",
        -49: "Invalid country.",
        -72: "Maximum number of joined games exceeded.",
        -82: "Too late to join this game.",
        -94: "Too many game joins too frequently. Try again later.",
        -96: "Not enough tickets to join this game.",
    }

    ACTIVATION_RESULT_MESSAGES = {
        -3: "User not found in game (join the game first or check game-server credentials).",
        -4: "Game not found.",
        -5: "User already exists in this game.",
        -6: "Country selection is required.",
        -7: "Country selection is impossible (the country may have just been taken).",
        -8: "Your account is in vacation mode.",
        -9: "Game is full.",
        -10: "Game is too old to join.",
        -11: "Your IP address is already in use in this game (anti-cheat conflict).",
        -12: "Game creation is still in progress.",
    }

    def __init__(
        self,
        config_path: str = "config.json",
        joiner: bool = False,
        dashboard: "_Dashboard | None" = None,
    ):
        """
        Initialize the game finder with configuration.

        Args:
            config_path: Path to the configuration file
            joiner: True for secondary accounts that only join matches found by the main account
            dashboard: Optional live one-page terminal dashboard
        """
        self.config_path = os.path.abspath(config_path)
        self.label = os.path.basename(config_path)
        self.joiner = joiner
        self.dashboard = dashboard
        self.config = self._load_config(config_path)
        criteria = self.config["search_criteria"]
        if not criteria.get("authHash"):
            raise ValueError(
                "Missing 'authHash' in search_criteria. Copy the 'uberAuthHash' "
                "value from your logged-in Conflict of Nations URL into "
                "config.json as 'authHash', along with a matching fresh "
                "'authTimestamp' (uberAuthTstamp) and 'authUserID' (uid)."
            )
        if self._auto_join_enabled() or joiner:
            missing = [
                key for key in ("gameAuth", "gameAuthTimestamp")
                if not criteria.get(key)
            ]
            if missing:
                raise ValueError(
                    "Auto-join is enabled but missing game-server credentials in "
                    "search_criteria: " + ", ".join(missing) + ". Copy the 'auth' "
                    "and 'authTstamp' values from the logged-in browser game client "
                    "URL into config.json as 'gameAuth' and 'gameAuthTimestamp'."
                )

        self.session = requests.Session()
        self.session.headers.update(self.config["headers"])
        self._thread_local = threading.local()
        self._worker_sessions: list[requests.Session] = []
        self._worker_sessions_lock = threading.Lock()
        self._request_counter = 0
        self._request_counter_lock = threading.Lock()
        self._search_executor: ThreadPoolExecutor | None = None

        # Set up logging once; each instance tags its lines with its config file name.
        _configure_logging(dashboard=self.dashboard)
        self.logger = AccountLoggerAdapter(
            logging.getLogger("game_finder"), {"label": self.label}
        )
        if self.dashboard is not None:
            self.dashboard.register_account(
                self.label,
                "Join" if self.joiner else "Main",
                self.config.get("target_country", "United States"),
            )
        self.logger.info(
            f"Loaded config {self.config_path} (user ID {criteria.get('authUserID')})"
        )
        self._configure_proxy()

    def _get_thread_session(self) -> requests.Session:
        """Return a thread-local requests.Session sharing headers and proxies."""
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(self.session.headers)
            if self.session.proxies:
                session.proxies.update(self.session.proxies)
            self._thread_local.session = session
            with self._worker_sessions_lock:
                self._worker_sessions.append(session)
        return session

    def close(self) -> None:
        """Shut down background search executor and close HTTP sessions."""
        if self._search_executor is not None:
            self._search_executor.shutdown(wait=True, cancel_futures=True)
            self._search_executor = None
        with self._worker_sessions_lock:
            for session in self._worker_sessions:
                session.close()
            self._worker_sessions.clear()
        self.session.close()

    @staticmethod
    def _normalize_proxy_url(proxy: str) -> str:
        """Validate a proxy URL, lowercase its scheme and map localhost to IPv4.

        Local proxy clients such as v2rayN/sing-box usually listen on IPv4
        only while 'localhost' may resolve to IPv6 (::1) first, so
        'socks5://localhost:1819' is normalized to 'socks5://127.0.0.1:1819'.
        """
        value = str(proxy).strip()
        if not value:
            return value
        if "://" not in value:
            raise ValueError(
                f"Invalid proxy '{proxy}': include a scheme, for example "
                "'socks5://localhost:1819' or 'http://localhost:10809'."
            )

        scheme, rest = value.split("://", 1)
        scheme = scheme.lower()
        if scheme not in ("http", "https", "socks4", "socks4a", "socks5", "socks5h"):
            raise ValueError(
                f"Unsupported proxy scheme '{scheme}'. Use http, https, "
                "socks4, socks4a, socks5, or socks5h."
            )

        if "@" in rest:
            userinfo, hostpart = rest.rsplit("@", 1)
            userinfo += "@"
        else:
            userinfo, hostpart = "", rest

        if hostpart.lower().startswith("localhost"):
            after = hostpart[len("localhost"):]
            if after == "" or after[0] in ":/":
                hostpart = "127.0.0.1" + after

        return f"{scheme}://{userinfo}{hostpart}"

    def _configure_proxy(self) -> None:
        """Route all requests through the configured HTTP/SOCKS proxy."""
        proxy = self.config.get("proxy")
        if not proxy:
            return

        if isinstance(proxy, str):
            proxy = proxy.strip()
            if not proxy:
                return
            normalized = self._normalize_proxy_url(proxy)
            proxies = {"http": normalized, "https": normalized}
        elif isinstance(proxy, dict):
            proxies = {}
            for key, value in proxy.items():
                proxy_key = str(key).strip().lower()
                if not proxy_key:
                    continue
                if proxy_key == "no_proxy":
                    proxies[proxy_key] = str(value)
                    continue
                normalized = self._normalize_proxy_url(value)
                if normalized:
                    proxies[proxy_key] = normalized
            if not proxies:
                return
        else:
            raise ValueError(
                "'proxy' must be a URL string or an object with 'http'/'https' values."
            )

        for value in proxies.values():
            if value.startswith(("socks4", "socks5")):
                try:
                    import socks  # noqa: F401
                except ImportError:
                    raise ValueError(
                        "SOCKS proxy requires PySocks. Install it with "
                        "'pip install \"requests[socks]\"' or "
                        "'pip install PySocks'."
                    )

        self.session.proxies.update(proxies)
        self.logger.info(f"Using proxy: {proxies.get('https') or proxies.get('http')}")

    def _auto_join_enabled(self) -> bool:
        """Return True when automatic join and country selection is enabled."""
        return bool(self.config.get("auto_join", False))

    def _next_request_id(self) -> int:
        """Return the next game-server request ID (thread-safe)."""
        with self._request_counter_lock:
            self._request_counter += 1
            return self._request_counter

    def _load_config(self, config_path: str) -> dict:
        """Load configuration from JSON file."""
        try:
            with open(config_path, 'r') as f:
                return json.load(f)
        except FileNotFoundError:
            raise FileNotFoundError(f"Configuration file '{config_path}' not found. Please create it first.")
        except json.JSONDecodeError:
            raise ValueError(f"Invalid JSON in configuration file '{config_path}'.")

    def _build_request_fields(self, page_number: int) -> dict[str, str]:
        """
        Build the ordered action fields for a specific game search page.

        The API signature is computed from the final field order, so the order
        here matches the official Conflict of Nations client.
        """
        criteria = self.config["search_criteria"]

        return {
            "global": str(criteria["global"]),
            "withoutMyGames": "1",
            "numEntriesPerPage": str(criteria["numEntriesPerPage"]),
            "page": str(page_number),
            "loadUserLoginData": "1",
            "lang": str(criteria["lang"]),
            "isFilterSearch": str(criteria["isFilterSearch"]),
            "openSlots": "1",
            "search": criteria["search"],
        }

    def _with_auth_fields(self, fields: dict[str, str]) -> dict[str, str]:
        """Append Web API authentication fields in the client's order."""
        criteria = self.config["search_criteria"]
        request_fields = dict(fields)
        request_fields["authTstamp"] = str(criteria["authTimestamp"])
        request_fields["authUserID"] = str(criteria["authUserID"])
        request_fields["source"] = self.SOURCE
        return request_fields

    @staticmethod
    def _sign_request(action: str, fields: dict[str, str], auth_hash: str) -> str:
        """
        Compute the API request hash the same way the game client does:
        sha1(api_key + action + raw_params_string + uber_auth_hash).
        """
        raw_params = "&".join(f"{key}={value}" for key, value in fields.items())
        payload = f"ingameCon{action}{raw_params}{auth_hash}"
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _build_request_data(self, fields: dict[str, str]) -> str:
        """URL-encode and base64-encode the request fields."""
        # encodeURIComponent-compatible encoding (spaces -> %20, parens kept)
        safe = "-_.!~*'()"
        data_string = "&".join(
            f"{quote(str(key), safe='')}={quote(str(value), safe=safe)}"
            for key, value in fields.items()
        )
        return base64.b64encode(data_string.encode("utf-8")).decode("ascii")

    def _build_api_request(self, action: str, fields: dict[str, str]) -> tuple[dict, dict, str]:
        """Build a signed Web API request for any action."""
        criteria = self.config["search_criteria"]
        request_fields = self._with_auth_fields(fields)
        request_hash = self._sign_request(action, request_fields, criteria["authHash"])

        query_params = {
            "action": action,
            "eID": "api",
            "key": self.API_KEY,
            "hash": request_hash,
            "outputFormat": "json",
            "apiVersion": self.API_VERSION,
            "L": "0",
            "source": self.SOURCE,
        }

        form_data = {"data": self._build_request_data(request_fields)}
        return query_params, form_data, self.config["base_url"]

    def _build_request_params(self, page_number: int) -> tuple[dict, dict, str]:
        """
        Build request parameters for the game search API call.

        Args:
            page_number: Page number (1-based)

        Returns:
            Tuple of (query_params, form_data, url)
        """
        return self._build_api_request("getGames", self._build_request_fields(page_number))

    def _make_api_call(
        self,
        action: str,
        fields: dict[str, str],
        session: requests.Session | None = None
    ) -> dict | None:
        """Make a signed Web API request for any action."""
        query_params, form_data, url = self._build_api_request(action, fields)
        http = session or self.session

        try:
            response = http.post(
                url,
                data=form_data,
                params=query_params,
                timeout=self.config["request_timeout"]
            )
            response.raise_for_status()
            data = response.json()
            result_code = data.get("resultCode")
            if result_code == -18:
                self.logger.error(
                    "Authentication failed: your authHash/authTimestamp are expired "
                    "or invalid. Copy fresh uberAuthHash, uberAuthTstamp and uid "
                    "values from a logged-in browser session into config.json."
                )
            elif (
                result_code not in (0, None)
                and not self._is_not_found_message(data.get("resultMessage"))
            ):
                self.logger.error(
                    f"API request '{action}' failed (code {result_code}): "
                    f"{data.get('resultMessage', 'Unknown error')}"
                )
            return data

        except requests.exceptions.RequestException as e:
            self.logger.error(f"API request '{action}' failed: {e}")
            return None
        except json.JSONDecodeError as e:
            self.logger.error(f"Failed to decode JSON response for '{action}': {e}")
            return None

    def _make_api_request(
        self,
        page_number: int,
        session: requests.Session | None = None
    ) -> dict | None:
        """
        Make an API request to get games data.

        Args:
            page_number: Page number (1-based)
            session: Optional requests.Session for thread-safe concurrent searches

        Returns:
            JSON response data or None if request failed
        """
        return self._make_api_call(
            "getGames",
            self._build_request_fields(page_number),
            session=session,
        )

    @staticmethod
    def _is_not_found_message(message) -> bool:
        """Return True when an API message only means no games were found."""
        if not isinstance(message, str):
            return False
        lowered = message.casefold()
        return (
            "not found" in lowered
            or "no games" in lowered
            or "no result" in lowered
        )

    def _extract_games_from_response(self, response_data: dict) -> list[GameInfo]:
        """
        Extract game information from API response.

        Args:
            response_data: JSON response from the API

        Returns:
            List of GameInfo objects
        """
        games = []

        if not isinstance(response_data, dict):
            self.logger.error(f"Unexpected API response: {response_data!r}")
            return games

        result = response_data.get("result")
        if not isinstance(result, dict) or "games" not in result:
            error_msg = response_data.get("resultMessage", "Unknown error")
            if self._is_not_found_message(error_msg):
                self.logger.debug(f"No games found in response: {error_msg}")
            else:
                self.logger.error(
                    f"Game search failed (code {response_data.get('resultCode')}): "
                    f"{error_msg}"
                )
            return games

        for game in result["games"]:
            properties = game.get("properties", {})
            game_info = GameInfo(
                game_id=properties.get("gameID", ""),
                title=properties.get("title", ""),
                open_slots=int(properties.get("openSlots", "0"))
            )
            games.append(game_info)

        return games

    def _get_page_count(self) -> int:
        """Number of result pages to search (uses 'pages' length if present)."""
        if isinstance(self.config.get("pages"), list) and self.config["pages"]:
            return len(self.config["pages"])
        return int(self.config.get("num_pages", 4))

    def _check_game_criteria(self, game: GameInfo) -> bool:
        """
        Check if a game meets the search criteria.

        Args:
            game: GameInfo object to check

        Returns:
            True if game meets criteria, False otherwise
        """
        target_title = self.config["search_criteria"]["target_title"]
        min_open_slots = self.config["search_criteria"]["min_open_slots"]

        return (game.title == target_title and
                game.open_slots >= min_open_slots)

    def search_games_on_page(
        self,
        page_index: int,
        session: requests.Session | None = None
    ) -> GameInfo | None:
        """
        Search for games on a specific page.

        Args:
            page_index: Index of the page to search (0-based)
            session: Optional requests.Session for thread-safe concurrent searches

        Returns:
            GameInfo object if suitable game found, None otherwise
        """
        if page_index >= self._get_page_count():
            self.logger.error(f"Page index {page_index} out of range")
            return None

        page_number = page_index + 1

        self.logger.debug(f"Searching page {page_number}...")

        response_data = self._make_api_request(page_number, session=session)
        if not response_data:
            return None

        games = self._extract_games_from_response(response_data)

        for game in games:
            if self._check_game_criteria(game):
                self.logger.info(f"Suitable game found: {game}")
                return game

        self.logger.debug(f"No suitable games found on page {page_number}")
        return None

    def _search_page_worker(self, page_index: int) -> GameInfo | None:
        """Worker that searches a single page using a thread-local HTTP session."""
        return self.search_games_on_page(
            page_index, session=self._get_thread_session()
        )

    def find_game(self) -> GameInfo | None:
        """
        Search for a suitable game across all configured pages concurrently.

        Returns:
            GameInfo object if suitable game found, None otherwise
        """
        self.logger.debug("Starting game search...")
        page_count = self._get_page_count()

        if page_count <= 0:
            self.logger.debug("No pages configured for search")
            return None

        if page_count == 1:
            return self.search_games_on_page(0)

        if self._search_executor is None:
            self._search_executor = ThreadPoolExecutor(max_workers=page_count)

        futures = [
            self._search_executor.submit(self._search_page_worker, page_index)
            for page_index in range(page_count)
        ]

        found_game: GameInfo | None = None
        for future in as_completed(futures):
            game = future.result()
            if game and found_game is None:
                found_game = game
                for pending in futures:
                    pending.cancel()
                break

        if found_game:
            return found_game

        self.logger.debug("No suitable games found across all pages")
        return None

    def _join_game_via_api(self, game_id: str, password: str = "") -> tuple[bool, str]:
        """Join a game through the signed joinGame Web API action."""
        criteria = self.config["search_criteria"]
        fields = {
            "userID": str(criteria["authUserID"]),
            "gameID": str(game_id),
            "password": password or "",
        }
        response = self._make_api_call("joinGame", fields)
        if response is None:
            return False, "Web API request failed."

        result_code = response.get("resultCode")
        if result_code != 0:
            detail = response.get("resultMessage") or "Unknown error"
            if result_code in self.API_RESULT_MESSAGES:
                detail = f"{self.API_RESULT_MESSAGES[result_code]} ({detail})"
            return False, f"joinGame failed (code {result_code}): {detail}"

        result = response.get("result")
        returned_id = None
        if isinstance(result, dict):
            returned_id = result.get("gameID")
        elif result not in (None, ""):
            returned_id = result
        if returned_id is not None and str(returned_id) != str(game_id):
            self.logger.warning(
                f"joinGame returned gameID {returned_id} (requested {game_id})."
            )
        return True, "Joined game via Web API."

    def _get_game_server(self, game_id: str) -> str | None:
        """Resolve the game-server hostname for a game."""
        response = self._make_api_call("getGameServer", {"gameID": str(game_id)})
        if response is None:
            return None
        if response.get("resultCode") != 0:
            self.logger.error(
                f"getGameServer failed (code {response.get('resultCode')}): "
                f"{response.get('resultMessage', 'Unknown error')}"
            )
            return None
        result = response.get("result")
        if isinstance(result, str) and result:
            return result
        if isinstance(result, dict):
            host = result.get("host") or result.get("result") or result.get("server")
            if host:
                return str(host)
        self.logger.error(f"Unexpected getGameServer result: {result!r}")
        return None

    def _game_server_url(self, host: str) -> str:
        """Build the HTTPS URL for a game server host."""
        if host.startswith("http://") or host.startswith("https://"):
            return host.rstrip("/") + "/"
        port = self.config.get("game_server_port") or self.config.get("port")
        suffix = ""
        if port and ":" not in host:
            suffix = f":{port}"
        return f"https://{host}{suffix}/"

    @staticmethod
    def _game_id_value(game_id: str):
        """Use a numeric gameID in game-server JSON when possible."""
        try:
            return int(game_id)
        except (TypeError, ValueError):
            return str(game_id)

    def _build_game_server_message(self, game_id: str, fields: dict) -> dict:
        """Add request envelope and game-server credentials to an action."""
        criteria = self.config["search_criteria"]
        message = {
            "@c": fields.get("@c"),
            "requestID": self._next_request_id(),
        }
        for key, value in fields.items():
            if key not in ("@c", "requestID"):
                message[key] = value

        message["version"] = self.CLIENT_VERSION
        message["client"] = self.CLIENT_NAME
        message["siteUserID"] = int(criteria["authUserID"])
        message["adminLevel"] = int(self.config.get("admin_level", 0))
        message["gameID"] = self._game_id_value(game_id)
        message["playerID"] = 0
        message["rights"] = self.config.get("game_rights")
        message["userAuth"] = str(criteria.get("gameAuth", ""))
        message["tstamp"] = str(criteria.get("gameAuthTimestamp", ""))
        return message

    @staticmethod
    def _get_switch_server_host(data: dict) -> str | None:
        """Extract a redirect host from an UltSwitchServerException response."""
        if not isinstance(data, dict):
            return None
        candidates = [data]
        result = data.get("result")
        if isinstance(result, dict):
            candidates.append(result)
            nested = result.get("result")
            if isinstance(nested, dict):
                candidates.append(nested)
        for candidate in candidates:
            host = candidate.get("newHostName") or candidate.get("newHost")
            if isinstance(host, str) and host:
                return host
        return None

    @staticmethod
    def _describe_server_result(result) -> str:
        """Return a readable message from a game-server result/exception."""
        if isinstance(result, dict):
            return str(
                result.get("detailMessage")
                or result.get("reason")
                or result.get("@c")
                or result
            )
        return str(result)

    def _game_server_request(
        self,
        host: str,
        game_id: str,
        fields: dict,
        max_redirects: int = 3
    ) -> tuple[dict | None, str]:
        """POST a signed action message to a game server, following redirects.

        Returns (response_data, final_host).
        """
        current_host = host
        for attempt in range(max_redirects + 1):
            url = self._game_server_url(current_host)
            message = self._build_game_server_message(game_id, fields)
            try:
                response = self.session.post(
                    url,
                    json=message,
                    timeout=self.config["request_timeout"]
                )
                response.raise_for_status()
                data = response.json()
            except requests.exceptions.RequestException as e:
                self.logger.error(f"Game server request to {url} failed: {e}")
                return None, current_host
            except json.JSONDecodeError as e:
                self.logger.error(f"Failed to decode game server response from {url}: {e}")
                return None, current_host

            new_host = self._get_switch_server_host(data)
            if new_host:
                if attempt >= max_redirects:
                    self.logger.error("Too many game server redirects.")
                    return None, current_host
                self.logger.info(f"Game server redirected to {new_host}; retrying...")
                current_host = new_host
                continue
            return data, current_host
        return None, current_host

    def _activation_fields(
        self,
        selected_player_id: int = -1,
        selected_team_id: int = -1,
        random_selection: bool = False
    ) -> dict:
        """Build fields for an UltActivateGameAction."""
        lang = str(self.config["search_criteria"].get("lang", "en"))
        return {
            "@c": "ultshared.action.UltActivateGameAction",
            "language": lang,
            "selectedPlayerID": int(selected_player_id),
            "selectedTeamID": int(selected_team_id),
            "randomTeamAndCountrySelection": bool(random_selection),
            "os": "Windows 10",
            "device": "desktop",
            "isMobileClient": False,
        }

    def _request_initial_state(self, host: str, game_id: str) -> tuple[dict | None, str]:
        """Request the initial game state from the game server.

        Returns (game_state, final_host).
        """
        lang = str(self.config["search_criteria"].get("lang", "en"))
        fields = {
            "@c": "ultshared.action.UltUpdateGameStateAction",
            "language": lang,
            "lastCallDuration": 0,
            "stateIDs": None,
            "tstamps": None,
        }
        data, final_host = self._game_server_request(host, game_id, fields)
        if not data:
            return None, final_host
        result = data.get("result")
        if isinstance(result, dict) and isinstance(result.get("states"), dict):
            return result, final_host
        self.logger.error(f"Failed to load game state: {self._describe_server_result(result)}")
        return None, final_host

    @staticmethod
    def _is_integer_result(result) -> bool:
        """True for JSON integer results (excluding booleans)."""
        return isinstance(result, int) and not isinstance(result, bool)

    @staticmethod
    def _parse_target_countries(value) -> list[str]:
        """Return ordered country choices; '*' means a random available country."""
        if isinstance(value, (list, tuple)):
            raw_items = [
                part
                for item in value
                for part in str(item).split(",")
            ]
        else:
            raw_items = str(value).split(",")

        choices = []
        for raw in raw_items:
            choice = str(raw).strip()
            if not choice:
                continue
            if "*" in choice:
                name_part = choice.replace("*", "").strip()
                if name_part:
                    choices.append(name_part)
                choices.append("*")
            else:
                choices.append(choice)
        return choices

    def _find_target_country(
        self,
        game_state: dict,
        country_name,
        parsed_choices: list[str] | None = None
    ) -> tuple[dict | None, dict | None, str, bool]:
        """Find an available player profile using the ordered country choices.

        Indexes players by normalized name in a single pass so lookups are
        O(players + choices). Returns (profile, game_info, error, used_random).
        """
        states = game_state.get("states", {})
        player_state = None
        game_info = None
        for state in states.values():
            if not isinstance(state, dict):
                continue
            state_class = state.get("@c")
            if state_class == "ultshared.UltPlayerState":
                player_state = state
            elif state_class == "ultshared.UltGameInfoState":
                game_info = state

        if player_state is None:
            return None, game_info, "game state did not contain player information.", False

        players = player_state.get("players", {})
        team_settings = game_info.get("teamSettings") if game_info else None

        def is_selectable(profile) -> bool:
            if not isinstance(profile, dict):
                return False
            if not profile.get("available") or profile.get("taken"):
                return False
            if profile.get("nativeComputer") and team_settings != 2:
                return False
            return True

        choices = (
            parsed_choices
            if parsed_choices is not None
            else self._parse_target_countries(country_name)
        )
        if not choices:
            return None, game_info, "no target countries are configured.", False

        # Single pass over all players to build normalized name index and wildcard pool.
        need_wildcard = "*" in choices
        profiles_by_name: dict[str, list[dict]] = {}
        selectable_all: list[dict] = []
        for profile in players.values():
            if not isinstance(profile, dict):
                continue
            if need_wildcard and is_selectable(profile):
                selectable_all.append(profile)
            for key in ("nationName", "defaultNationName"):
                raw_name = profile.get(key)
                if isinstance(raw_name, str):
                    normalized = raw_name.strip().casefold()
                    if normalized:
                        bucket = profiles_by_name.setdefault(normalized, [])
                        if not bucket or bucket[-1] is not profile:
                            bucket.append(profile)

        failures = []
        for choice in choices:
            if choice == "*":
                if selectable_all:
                    return random.choice(selectable_all), game_info, "", True
                failures.append("'*' (no available country)")
                continue

            matches = profiles_by_name.get(choice.casefold())
            if not matches:
                failures.append(f"'{choice}' (not found)")
                continue

            for profile in matches:
                if is_selectable(profile):
                    return profile, game_info, "", False

            failures.append(f"'{choice}' (not available)")

        return (
            None,
            game_info,
            "none of the target countries are available: " + ", ".join(failures),
            False
        )

    @staticmethod
    def _selected_team_id_for_country(profile: dict, game_info: dict | None) -> int:
        """Choose the selectedTeamID the game client would send for this country."""
        team_settings = game_info.get("teamSettings") if game_info else None
        if team_settings in (1, 2):  # FREE or SCENARIO teams
            team_id = profile.get("teamID")
            return int(team_id) if team_id is not None else -1
        return -1  # DYNAMIC or NONE teams

    def join_and_select_country(
        self,
        game_id: str,
        known_host: str | None = None
    ) -> JoinResult:
        """
        Join a game, activate it on its game server, and select the configured country.

        When known_host is provided (e.g. from the main account), skips the
        redundant getGameServer Web API call.
        When skip_initial_activation is true in config, skips the initial
        selectedPlayerID=-1 probe and fetches game state immediately.
        """
        target_country_value = self.config.get("target_country", "United States")
        target_countries = self._parse_target_countries(target_country_value)
        has_wildcard = "*" in target_countries
        password = str(self.config.get("join_password", "") or "")
        skip_initial_activation = bool(self.config.get("skip_initial_activation", False))

        self.logger.info(f"Joining game {game_id}...")
        joined, message = self._join_game_via_api(game_id, password)
        if not joined:
            self.logger.error(f"Could not join game {game_id}: {message}")
            return JoinResult(False, False, message=message)

        if known_host:
            host = known_host
            self.logger.info(f"Joined game {game_id}. Reusing game server {host}...")
        else:
            self.logger.info(f"Joined game {game_id}. Resolving game server...")
            host = self._get_game_server(game_id)
            if not host:
                return JoinResult(
                    False,
                    True,
                    message=f"Joined game {game_id}, but could not find its game server."
                )

        if not skip_initial_activation:
            self.logger.info(f"Activating game {game_id} on {host}...")
            response, host = self._game_server_request(
                host, game_id, self._activation_fields()
            )
            if response is None:
                return JoinResult(
                    False,
                    True,
                    message=f"Joined game {game_id}, but activation request failed.",
                    host=host,
                )

            result = response.get("result")
            if not self._is_integer_result(result):
                detail = self._describe_server_result(result)
                return JoinResult(
                    False,
                    True,
                    message=f"Activation failed for game {game_id}: {detail}",
                    host=host,
                )

            if result >= 0:
                self.logger.info(f"Game {game_id} activated (player ID {result}).")
                return JoinResult(
                    True,
                    True,
                    player_id=result,
                    message=f"Joined game {game_id} as player ID {result}.",
                    host=host,
                )

            if result != -6:
                detail = self.ACTIVATION_RESULT_MESSAGES.get(result, "Unknown error")
                self.logger.error(
                    f"Activation rejected for game {game_id}: {detail} (code {result})"
                )
                return JoinResult(
                    False,
                    True,
                    message=f"Activation rejected for game {game_id} (code {result}): {detail}",
                    host=host,
                )

            self.logger.info(
                f"Country selection required for game {game_id}; loading game state..."
            )
        else:
            self.logger.info(
                f"Skipping initial activation probe for game {game_id}; loading game state..."
            )

        game_state, host = self._request_initial_state(host, game_id)
        if not game_state:
            if len(target_countries) > 1 or has_wildcard:
                country_label = "one of the configured target countries"
            elif target_countries:
                country_label = target_countries[0]
            else:
                country_label = "the configured target country"
            return JoinResult(
                False,
                True,
                message=(
                    f"Joined game {game_id}, but could not load game state to "
                    f"select {country_label}."
                ),
                host=host,
            )

        profile, game_info, error, used_random = self._find_target_country(
            game_state, target_country_value, parsed_choices=target_countries
        )
        if profile is None:
            return JoinResult(
                False,
                True,
                message=f"Joined game {game_id}, but {error}",
                host=host,
            )

        selected_country = str(
            profile.get("nationName")
            or profile.get("defaultNationName")
            or "unknown country"
        )

        player_id = int(profile.get("playerID"))
        selected_team_id = self._selected_team_id_for_country(profile, game_info)
        selection_label = (
            f"random available country: {selected_country}"
            if used_random
            else selected_country
        )
        self.logger.info(
            f"Selecting {selection_label} "
            f"(player ID {player_id}, team ID {selected_team_id})..."
        )
        response, host = self._game_server_request(
            host,
            game_id,
            self._activation_fields(
                selected_player_id=player_id,
                selected_team_id=selected_team_id,
                random_selection=False
            )
        )
        if response is None:
            return JoinResult(
                False,
                True,
                country=selected_country,
                message=f"Country selection request failed for game {game_id}.",
                host=host,
            )

        result = response.get("result")
        if not self._is_integer_result(result):
            detail = self._describe_server_result(result)
            return JoinResult(
                False,
                True,
                country=selected_country,
                message=f"Country selection failed for game {game_id}: {detail}",
                host=host,
            )

        if result >= 0:
            self.logger.info(
                f"Joined game {game_id} and selected {selected_country} "
                f"(player ID {result})."
            )
            return JoinResult(
                True,
                True,
                player_id=result,
                country=selected_country,
                message=(
                    f"Joined game {game_id} and selected {selected_country} "
                    f"(player ID {result})."
                ),
                host=host,
            )

        detail = self.ACTIVATION_RESULT_MESSAGES.get(result, "Unknown error")
        self.logger.error(
            f"Country selection rejected for game {game_id}: {detail} (code {result})"
        )
        return JoinResult(
            False,
            True,
            country=selected_country,
            message=(
                f"Country selection rejected for game {game_id} "
                f"(code {result}): {detail}"
            ),
            host=host,
        )

    def _fetch_text_endpoint(self, url: str, timeout: float) -> str:
        """Fetch a plain-text endpoint using a thread-local session."""
        session = self._get_thread_session()
        response = session.get(url, timeout=timeout)
        response.raise_for_status()
        return response.text.strip() or "unknown"

    def _fetch_ip_info(self) -> Optional[Tuple[str, str]]:
        """Return (public IP, country) from ifconfig.co using the configured proxy."""
        timeout = self.config["request_timeout"]
        session = self._get_thread_session()
        try:
            response = session.get(
                "https://ifconfig.co/json", timeout=timeout
            )
            response.raise_for_status()
            data = response.json()
            ip = str(data.get("ip") or "unknown")
            country = str(
                data.get("country") or data.get("country_iso") or "unknown"
            )
            return ip, country
        except (requests.exceptions.RequestException, ValueError) as e:
            self.logger.warning(f"ifconfig.co/json check failed: {e}")

        # Fallback to the simple text endpoints concurrently.
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                country_future = executor.submit(
                    self._fetch_text_endpoint, "https://ifconfig.co/country", timeout
                )
                ip_future = executor.submit(
                    self._fetch_text_endpoint, "https://ifconfig.co/ip", timeout
                )
                country = country_future.result()
                ip = ip_future.result()
            return ip, country
        except requests.exceptions.RequestException as e:
            self.logger.error(f"IP check failed: {e}")
            return None

    def _ui_active(self) -> bool:
        return self.dashboard is not None and self.dashboard.enabled

    def _set_account_status(self, status: str, detail: str = "", **extra) -> None:
        if self.dashboard is not None:
            self.dashboard.update_account(
                self.label, status=status, detail=detail, **extra
            )

    def _print_ip_result(self, info: Optional[Tuple[str, str]]) -> bool:
        """Print/update and log a fetched (ip, country) result."""
        if info:
            ip, country = info
            self._set_account_status("Ready", ip=ip, geo=country)
            if not self._ui_active():
                print(f"[{self.label}] Public IP: {ip}  Country: {country}")
            self.logger.info(f"Public IP check: {ip} ({country})")
            return True

        self._set_account_status("IP Error", detail="check failed")
        if not self._ui_active():
            print(f"[{self.label}] ⚠️ Could not verify the public IP/country.")
        self.logger.error("Could not verify the public IP/country.")
        return False

    def print_ip_info(self) -> bool:
        """Fetch and print this account's public IP/country.

        Returns True when the check succeeded (or is disabled), False when the
        public IP/country could not be verified.
        """
        if not self.config.get("ip_check", True):
            self._set_account_status("Ready", ip="disabled", geo="-")
            if not self._ui_active():
                print(f"[{self.label}] IP check disabled.")
            return True

        return self._print_ip_result(self._fetch_ip_info())

    def check_ip_and_confirm(self) -> bool:
        """Print this account's public IP/country and ask whether to continue."""
        if not self.config.get("ip_check", True):
            return True

        info_ok = self.print_ip_info()

        if not self.config.get("ip_check_confirm", True):
            return True

        if not sys.stdin.isatty():
            self.logger.info("Non-interactive session; continuing after IP check.")
            return True

        prompt = (
            "Proceed with matchmaking? [y/N]: "
            if info_ok
            else "Continue anyway? [y/N]: "
        )
        try:
            answer = input(prompt).strip().casefold()
        except EOFError:
            return False
        return answer in ("y", "yes")

    def _print_manual_country_instruction(self) -> None:
        """Tell the user this account joined but country selection needs manual action."""
        message = (
            "The account is joined to this game, but automatic country "
            "selection did not finish. Choose a country manually in the game."
        )
        self.logger.error(message)
        if not self._ui_active():
            print(f"[{self.label}] {message}")

    def _report_join_result(self, result: JoinResult) -> None:
        """Log and display the outcome of an account's join attempt."""
        if result.success:
            detail = f"player {result.player_id}"
            if result.country:
                detail = f"{result.country} (#{result.player_id})"
            self._set_account_status("Joined", detail=detail)
            self.logger.info(result.message)
            if not self._ui_active():
                print(f"\n✅ [{self.label}] JOINED GAME! ✅")
                print(result.message)
            return

        if result.joined:
            self._set_account_status("Manual", detail=result.country or result.message)
        else:
            self._set_account_status("Failed", detail=result.message)
        self.logger.error(f"Auto-join failed: {result.message}")
        if not self._ui_active():
            print(f"\n❌ [{self.label}] Auto-join failed: {result.message}")
        if result.joined:
            self._print_manual_country_instruction()

    def _sleep_remaining_interval(self, poll_started_at: float) -> None:
        """Sleep only the remaining portion of search_interval after a poll."""
        interval = float(self.config["search_interval"])
        elapsed = time.monotonic() - poll_started_at
        remaining = interval - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def run_continuous_search(self, joiners: list["ConflictNationsGameFinder"] | None = None):
        """
        Run continuous search until a suitable game is found.

        Only this (main) instance searches. When auto-join is enabled, the main
        account joins first (resolving the game-server host), then all joiner
        configs join the same game concurrently while reusing that host.
        """
        joiners = joiners or []
        criteria = self.config["search_criteria"]
        status_log_interval = float(self.config.get("status_log_interval", 30))
        ui_active = self._ui_active()
        status_line = None if ui_active else _SearchStatusLine(self.logger, status_log_interval)
        started_at = time.monotonic()
        attempts = 0

        if self.dashboard is not None:
            self.dashboard.set_search_info(
                target_title=str(criteria["target_title"]),
                min_open_slots=int(criteria["min_open_slots"]),
                page_count=self._get_page_count(),
                search_interval=float(self.config["search_interval"]),
            )
            self.dashboard.set_phase("Searching", footer="Press Ctrl+C to stop.")
            self._set_account_status("Searching")

        self.logger.info(
            f"Searching for '{criteria['target_title']}' "
            f"(min open slots: {criteria['min_open_slots']}, "
            f"pages: {self._get_page_count()})..."
        )
        if joiners:
            self.logger.info(
                "Joiner configs: " + ", ".join(joiner.label for joiner in joiners)
            )

        try:
            while True:
                if status_line is not None:
                    status_line.clear()
                poll_started_at = time.monotonic()
                attempts += 1
                game = self.find_game()
                if game:
                    if self.dashboard is not None:
                        self.dashboard.set_search_progress(
                            attempts, time.monotonic() - started_at
                        )
                        self.dashboard.set_found_game(game)
                    self.logger.info(f"SUCCESS! Game found: {game}")
                    if not ui_active:
                        print("\n🎉 GAME FOUND! 🎉")
                        print(f"Game ID: {game.game_id}")
                        print(f"Title: {game.title}")
                        print(f"Open Slots: {game.open_slots}")

                    if not self._auto_join_enabled():
                        if joiners:
                            self.logger.warning(
                                "auto_join is disabled in the main config; "
                                "joiner configs will not join."
                            )
                        if self.dashboard is not None:
                            self.dashboard.set_phase("Match Found")
                            self._set_account_status("Found", detail=f"game {game.game_id}")
                        break

                    if self.dashboard is not None:
                        self.dashboard.set_phase("Joining")
                        self._set_account_status("Joining")

                    join_result = self.join_and_select_country(game.game_id)
                    self._report_join_result(join_result)
                    if not join_result.joined:
                        self.logger.info(
                            f"Could not join this game. Waiting {self.config['search_interval']} "
                            "seconds before retry..."
                        )
                        if self.dashboard is not None:
                            self.dashboard.set_phase("Searching", footer="Press Ctrl+C to stop.")
                        self._sleep_remaining_interval(poll_started_at)
                        continue

                    total = 1
                    successful = 1 if join_result.success else 0
                    if joiners:
                        for joiner in joiners:
                            joiner._set_account_status("Joining")
                        with ThreadPoolExecutor(max_workers=len(joiners)) as executor:
                            future_to_joiner = {
                                executor.submit(
                                    joiner.join_and_select_country,
                                    game.game_id,
                                    known_host=join_result.host,
                                ): joiner
                                for joiner in joiners
                            }
                            results_by_joiner: dict[int, JoinResult] = {}
                            for future in as_completed(future_to_joiner):
                                joiner = future_to_joiner[future]
                                results_by_joiner[id(joiner)] = future.result()

                        for joiner in joiners:
                            total += 1
                            joiner_result = results_by_joiner[id(joiner)]
                            joiner._report_join_result(joiner_result)
                            if joiner_result.success:
                                successful += 1

                        summary = (
                            f"{successful}/{total} accounts fully joined "
                            f"game {game.game_id}."
                        )
                        self.logger.info(summary)
                        if self.dashboard is not None:
                            self.dashboard.set_phase("Done", footer=summary)
                        else:
                            print(f"\n{summary}")
                    else:
                        if self.dashboard is not None:
                            final_phase = "Joined" if join_result.success else "Action Needed"
                            self.dashboard.set_phase(final_phase, footer=join_result.message)
                    break
                else:
                    elapsed = time.monotonic() - started_at
                    if self.dashboard is not None:
                        self.dashboard.set_search_progress(attempts, elapsed)
                    elif status_line is not None:
                        status_line.update(
                            f"Searching... waiting for a matching game "
                            f"(attempt {attempts}, elapsed {elapsed:.0f}s)"
                        )

                self._sleep_remaining_interval(poll_started_at)
        finally:
            if status_line is not None:
                status_line.clear()
            if self._search_executor is not None:
                self._search_executor.shutdown(wait=True, cancel_futures=True)
                self._search_executor = None


def discover_joiner_configs(main_config_path: str) -> list[str]:
    """Find extra config*.json files next to the main config, excluding the main one."""
    directory = os.path.dirname(os.path.abspath(main_config_path))
    main_real = os.path.realpath(main_config_path)
    joiners = []
    for candidate in sorted(glob.glob(os.path.join(directory, "config*.json"))):
        if os.path.realpath(candidate) == main_real:
            continue
        if os.path.isfile(candidate):
            joiners.append(candidate)
    return joiners


def confirm_ip_checks(
    finders: list["ConflictNationsGameFinder"],
    dashboard: "_Dashboard | None" = None,
) -> bool:
    """Fetch every account's IP/country concurrently, display in order, then confirm once."""
    ui_active = dashboard is not None and dashboard.enabled
    if ui_active:
        dashboard.set_phase("IP Check", footer="Checking public IP/country...")
    else:
        print("\n=== IP check ===")

    all_ok = True
    needs_confirm = False

    to_check = [f for f in finders if f.config.get("ip_check", True)]
    for finder in to_check:
        finder._set_account_status("Checking IP")

    fetched: dict[int, Optional[Tuple[str, str]]] = {}
    if len(to_check) == 1:
        fetched[id(to_check[0])] = to_check[0]._fetch_ip_info()
    elif to_check:
        with ThreadPoolExecutor(max_workers=len(to_check)) as executor:
            future_map = {
                executor.submit(finder._fetch_ip_info): finder
                for finder in to_check
            }
            for future in as_completed(future_map):
                finder = future_map[future]
                fetched[id(finder)] = future.result()

    for finder in finders:
        if not finder.config.get("ip_check", True):
            finder._set_account_status("Ready", ip="disabled", geo="-")
            if not ui_active:
                print(f"[{finder.label}] IP check disabled.")
            info_ok = True
        else:
            info_ok = finder._print_ip_result(fetched[id(finder)])
            if finder.config.get("ip_check_confirm", True):
                needs_confirm = True
        all_ok = all_ok and info_ok
    if not ui_active:
        print()

    if not needs_confirm:
        return True

    if not sys.stdin.isatty():
        logging.getLogger("game_finder").info(
            "Non-interactive session; continuing after IP checks."
        )
        return True

    prompt = (
        "Proceed with matchmaking? [y/N]: "
        if all_ok
        else "Continue anyway? [y/N]: "
    )
    if ui_active:
        dashboard.set_phase("Confirm", footer="Waiting for confirmation...")
    try:
        answer = input(prompt).strip().casefold()
    except EOFError:
        return False
    return answer in ("y", "yes")


class _TestDashboard:
    """Single-page live terminal dashboard for `confess test`."""

    _RESET = "\033[0m"
    _BOLD = "\033[1m"
    _DIM = "\033[2m"
    _CYAN = "\033[36m"
    _GREEN = "\033[32m"
    _YELLOW = "\033[33m"
    _RED = "\033[31m"

    def __init__(self, config_path: str):
        self.stream = sys.stdout
        term = os.environ.get("TERM", "")
        self.enabled = self.stream.isatty() and term.lower() != "dumb"
        self._screen_initialized = False
        self.config_path = config_path
        self.phase = "Testing"
        self.footer = "Running read-only connectivity and API checks..."
        self.proxy_label = "none"
        self.rows: list[dict[str, str]] = []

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
        s = status.upper()
        if s in ("PASS", "PASSED", "OK"):
            return (self._GREEN,)
        if s in ("FAIL", "FAILED", "ERROR"):
            return (self._RED,)
        if s in ("SKIP", "RUN", "TESTING"):
            return (self._YELLOW,)
        return ()

    def add_row(self, name: str, method: str) -> int:
        self.rows.append({
            "name": name,
            "method": method,
            "status": "WAIT",
            "time": "-",
            "detail": "",
        })
        return len(self.rows) - 1

    def update_row(self, idx: int, status: str, elapsed_ms: float | None = None, detail: str = "") -> None:
        row = self.rows[idx]
        row["status"] = status
        row["time"] = f"{elapsed_ms:.0f}ms" if elapsed_ms is not None else "-"
        row["detail"] = detail
        if not self.enabled:
            print(
                f"[{status:<4}] {row['method']:<4} {row['name']:<30} "
                f"{row['time']:>7}  {detail}"
            )
        else:
            self.render()

    def set_phase(self, phase: str, footer: str = "") -> None:
        self.phase = phase
        self.footer = footer
        if self.enabled:
            self.render()

    def render(self) -> None:
        if not self.enabled:
            return

        size = shutil.get_terminal_size((100, 24))
        width = max(50, size.columns)
        rule_width = min(width, 100)
        rule = self._color("─" * rule_width, self._DIM)

        lines: list[str] = []
        title = "Conflict of Nations Self-Test"
        phase_text = f"Status: {self.phase}"
        gap = max(2, rule_width - len(title) - len(phase_text))
        lines.append(
            self._color(title, self._BOLD, self._CYAN)
            + (" " * gap)
            + self._color(phase_text, *self._status_color(self.phase))
        )
        lines.append(rule)
        lines.append(self._clip(f"Config: {self.config_path}  |  Proxy: {self.proxy_label}", width))
        lines.append("")
        lines.append(self._color("Checks", self._BOLD))
        lines.append(
            self._color(
                self._clip(
                    f"  {'Endpoint / Action':<30} {'Verb':<5} {'State':<6} {'Time':>7}  Detail",
                    width,
                ),
                self._DIM,
            )
        )
        for row in self.rows:
            prefix = (
                f"  {self._clip(row['name'], 30):<30} "
                f"{row['method']:<5} "
            )
            state_str = f"{row['status']:<6}"
            time_str = f" {row['time']:>7}  "
            avail = max(6, width - len(prefix) - len(state_str) - len(time_str))
            detail = self._clip(row["detail"], avail)
            lines.append(
                prefix
                + self._color(state_str, *self._status_color(row["status"]))
                + self._color(time_str, self._DIM)
                + detail
            )

        if self.footer:
            lines.append("")
            lines.append(self._color(self._clip(self.footer, width), self._DIM))

        prefix_ctrl = "\033[H" if self._screen_initialized else "\033[2J\033[H"
        self._screen_initialized = True
        frame = prefix_ctrl + "\n".join(line + "\033[K" for line in lines) + "\n\033[J"
        self.stream.write(frame)
        self.stream.flush()


def run_self_test(config_path: str = "config.json") -> int:
    """Run read-only connectivity and API checks using the main config."""
    ui = _TestDashboard(os.path.abspath(config_path))
    idx_cfg = ui.add_row("Config & credentials", "LOAD")
    idx_ip_json = ui.add_row("ifconfig.co/json", "GET")
    idx_ip_country = ui.add_row("ifconfig.co/country", "GET")
    idx_ip_ip = ui.add_row("ifconfig.co/ip", "GET")
    idx_base = ui.add_row("conflictnations.com base_url", "GET")
    idx_games = ui.add_row("Web API: getGames (page 1)", "POST")
    idx_gs = ui.add_row("Web API: getGameServer", "POST")
    idx_state = ui.add_row("Game server: UpdateGameState", "POST")
    idx_join = ui.add_row("Web API: joinGame", "POST")
    idx_act = ui.add_row("Game server: ActivateGame", "POST")

    ui.render()
    passed = 0
    failed = 0
    skipped = 0

    def mark_pass(idx: int, ms: float | None, detail: str) -> None:
        nonlocal passed
        passed += 1
        ui.update_row(idx, "PASS", ms, detail)

    def mark_fail(idx: int, ms: float | None, detail: str) -> None:
        nonlocal failed
        failed += 1
        ui.update_row(idx, "FAIL", ms, detail)

    def mark_skip(idx: int, detail: str) -> None:
        nonlocal skipped
        skipped += 1
        ui.update_row(idx, "SKIP", None, detail)

    # 1. Load config & validate credentials without printing secrets.
    if ui.enabled and not logging.getLogger().handlers:
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        fh = logging.FileHandler("game_finder.log")
        fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        root.addHandler(fh)

    t0 = time.monotonic()
    finder: ConflictNationsGameFinder | None = None
    try:
        finder = ConflictNationsGameFinder(config_path)
        ms = (time.monotonic() - t0) * 1000
        criteria = finder.config["search_criteria"]
        proxy_val = finder.session.proxies.get("https") or finder.session.proxies.get("http")
        ui.proxy_label = proxy_val if proxy_val else "none"
        mark_pass(idx_cfg, ms, f"userID={criteria.get('authUserID')} auto_join={finder._auto_join_enabled()}")
    except Exception as exc:
        ms = (time.monotonic() - t0) * 1000
        mark_fail(idx_cfg, ms, str(exc))
        for i in (idx_ip_json, idx_ip_country, idx_ip_ip, idx_base, idx_games, idx_gs, idx_state):
            mark_skip(i, "config invalid")
        mark_skip(idx_join, "mutating action")
        mark_skip(idx_act, "mutating action")
        ui.set_phase("Failed", footer=f"{passed} passed, {failed} failed, {skipped} skipped")
        return 1

    timeout = min(float(finder.config.get("request_timeout", 15)), 15.0)
    http = finder.session

    def probe_get(idx: int, url: str, expect_json: bool = False) -> None:
        ui.update_row(idx, "RUN", None, "checking...")
        start = time.monotonic()
        try:
            resp = http.get(url, timeout=timeout)
            elapsed = (time.monotonic() - start) * 1000
            if resp.status_code != 200:
                mark_fail(idx, elapsed, f"HTTP {resp.status_code}")
                return
            if expect_json:
                data = resp.json()
                ip = data.get("ip") or "?"
                country = data.get("country") or data.get("country_iso") or "?"
                mark_pass(idx, elapsed, f"HTTP 200 ({ip}, {country})")
            else:
                text = resp.text.strip().replace("\n", " ")[:40]
                if "conflictnations.com" in url:
                    mark_pass(idx, elapsed, "HTTP 200 reachable")
                else:
                    mark_pass(idx, elapsed, f"HTTP 200 ({text})")
        except Exception as exc:
            elapsed = (time.monotonic() - start) * 1000
            mark_fail(idx, elapsed, f"{type(exc).__name__}: {exc}")

    try:
        probe_get(idx_ip_json, "https://ifconfig.co/json", expect_json=True)
        probe_get(idx_ip_country, "https://ifconfig.co/country")
        probe_get(idx_ip_ip, "https://ifconfig.co/ip")
        probe_get(idx_base, finder.config.get("base_url", "https://www.conflictnations.com/index.php"))

        # Signed Web API: getGames (page 1)
        ui.update_row(idx_games, "RUN", None, "calling...")
        start = time.monotonic()
        games_resp = finder._make_api_request(1)
        elapsed = (time.monotonic() - start) * 1000
        sample_gid: str | None = None
        if not isinstance(games_resp, dict):
            mark_fail(idx_games, elapsed, "no response / request failed")
        else:
            code = games_resp.get("resultCode")
            if code != 0:
                msg = games_resp.get("resultMessage") or "unknown error"
                mark_fail(idx_games, elapsed, f"code {code}: {msg}")
            else:
                result = games_resp.get("result")
                games = result.get("games", []) if isinstance(result, dict) else []
                if games:
                    props = games[0].get("properties", {})
                    sample_gid = str(props.get("gameID", "") or "") or None
                    title = str(props.get("title", ""))
                    mark_pass(idx_games, elapsed, f"{len(games)} games (sample #{sample_gid}: {title})")
                else:
                    mark_pass(idx_games, elapsed, "code 0 (0 games returned)")

        # Signed Web API: getGameServer
        host: str | None = None
        if not sample_gid:
            mark_skip(idx_gs, "no sample gameID from getGames")
        else:
            ui.update_row(idx_gs, "RUN", None, f"game #{sample_gid}...")
            start = time.monotonic()
            gs_resp = finder._make_api_call("getGameServer", {"gameID": sample_gid})
            elapsed = (time.monotonic() - start) * 1000
            if not isinstance(gs_resp, dict):
                mark_fail(idx_gs, elapsed, "no response / request failed")
            elif gs_resp.get("resultCode") != 0:
                mark_fail(
                    idx_gs,
                    elapsed,
                    f"code {gs_resp.get('resultCode')}: {gs_resp.get('resultMessage', 'unknown')}",
                )
            else:
                result = gs_resp.get("result")
                if isinstance(result, str) and result:
                    host = result
                elif isinstance(result, dict):
                    h = result.get("host") or result.get("result") or result.get("server")
                    host = str(h) if h else None
                if host:
                    mark_pass(idx_gs, elapsed, f"host={host}")
                else:
                    mark_fail(idx_gs, elapsed, f"unexpected result: {result!r}")

        # Game server: UltUpdateGameStateAction
        if not host or not sample_gid:
            mark_skip(idx_state, "no resolved game server")
        elif not finder.config["search_criteria"].get("gameAuth") or not finder.config["search_criteria"].get("gameAuthTimestamp"):
            mark_skip(idx_state, "gameAuth / gameAuthTimestamp not configured")
        else:
            ui.update_row(idx_state, "RUN", None, f"{host}...")
            start = time.monotonic()
            state, final_host = finder._request_initial_state(host, sample_gid)
            elapsed = (time.monotonic() - start) * 1000
            if isinstance(state, dict) and isinstance(state.get("states"), dict):
                states = state["states"]
                mark_pass(idx_state, elapsed, f"{final_host} ({len(states)} states)")
            else:
                mark_fail(idx_state, elapsed, f"failed on {final_host} (check gameAuth/log)")

        mark_skip(idx_join, "skipped (mutating action)")
        mark_skip(idx_act, "skipped (mutating action)")
    finally:
        finder.close()

    summary = f"{passed} passed, {failed} failed, {skipped} skipped"
    ui.set_phase("Passed" if failed == 0 else "Failed", footer=summary)
    if not ui.enabled:
        print(f"\nSummary: {summary}")
    return 0 if failed == 0 else 1


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        config_path = sys.argv[2] if len(sys.argv) > 2 else "config.json"
        raise SystemExit(run_self_test(config_path))

    parser = argparse.ArgumentParser(
        description=(
            "Conflict of Nations Game Finder. The first config searches for games; "
            "additional configs join the same game concurrently."
        )
    )
    parser.add_argument(
        "configs",
        nargs="*",
        help=(
            "Config files: MAIN_CONFIG [JOINER_CONFIG ...]. With no arguments, "
            "uses config.json and auto-discovers extra config*.json files next to it."
        ),
    )
    args = parser.parse_args()

    if args.configs:
        config_paths = args.configs
    else:
        main_config_path = "config.json"
        config_paths = [main_config_path] + discover_joiner_configs(main_config_path)

    dashboard = _Dashboard()
    all_finders: list[ConflictNationsGameFinder] = []
    try:
        seen_paths = set()
        for path in config_paths:
            real_path = os.path.realpath(path)
            if real_path in seen_paths:
                raise ValueError(f"Duplicate config file: {path}")
            seen_paths.add(real_path)

        main_finder = ConflictNationsGameFinder(config_paths[0], dashboard=dashboard)
        all_finders.append(main_finder)
        joiner_configs = config_paths[1:]
        joiners = []
        if main_finder._auto_join_enabled():
            joiners = [
                ConflictNationsGameFinder(path, joiner=True, dashboard=dashboard)
                for path in joiner_configs
            ]
            all_finders.extend(joiners)
        elif joiner_configs:
            main_finder.logger.warning(
                "Joiner configs were provided but auto_join is disabled in the "
                "main config; they will not join."
            )

        criteria = main_finder.config["search_criteria"]
        dashboard.set_search_info(
            target_title=str(criteria["target_title"]),
            min_open_slots=int(criteria["min_open_slots"]),
            page_count=main_finder._get_page_count(),
            search_interval=float(main_finder.config["search_interval"]),
        )

        if not confirm_ip_checks(all_finders, dashboard=dashboard):
            dashboard.set_phase("Cancelled", footer="Matchmaking cancelled.")
            if not dashboard.enabled:
                print("Matchmaking cancelled.")
            return

        main_finder.run_continuous_search(joiners)
    except KeyboardInterrupt:
        dashboard.set_phase("Interrupted", footer="Search interrupted by user. Goodbye!")
        if not dashboard.enabled:
            print("\n\nSearch interrupted by user. Goodbye!")
    except Exception as e:
        dashboard.set_phase("Error", footer=str(e))
        if not dashboard.enabled:
            print(f"An error occurred: {e}")
        logging.error(f"Unexpected error: {e}")
    finally:
        for finder in all_finders:
            finder.close()


if __name__ == "__main__":
    main()
