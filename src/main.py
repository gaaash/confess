"""
Conflict of Nations Game Finder

A professional tool for automatically finding available games in Conflict of Nations
that match specific criteria. When auto-join is enabled, it also joins the found game
and selects the configured country. One main config searches for games; additional
configs join the same game with their own target countries.

Author: gash
Version: 0.2.0
"""

import argparse
import base64
import glob
import hashlib
import json
import logging
import os
import random
import sys
import time
from dataclasses import dataclass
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


class AccountLoggerAdapter(logging.LoggerAdapter):
    """Prefix log messages with the account's config file name."""

    def process(self, msg, kwargs):
        label = self.extra.get("label") if self.extra else None
        if label:
            msg = f"[{label}] {msg}"
        return msg, kwargs


def _configure_logging() -> None:
    """Configure shared logging once for all account instances."""
    if logging.getLogger().handlers:
        return
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler('game_finder.log'),
            logging.StreamHandler()
        ]
    )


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

    def __init__(self, config_path: str = "config.json", joiner: bool = False):
        """
        Initialize the game finder with configuration.

        Args:
            config_path: Path to the configuration file
            joiner: True for secondary accounts that only join matches found by the main account
        """
        self.config_path = os.path.abspath(config_path)
        self.label = os.path.basename(config_path)
        self.joiner = joiner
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
        self._request_counter = 0

        # Set up logging once; each instance tags its lines with its config file name.
        _configure_logging()
        self.logger = AccountLoggerAdapter(
            logging.getLogger("game_finder"), {"label": self.label}
        )
        self.logger.info(
            f"Loaded config {self.config_path} (user ID {criteria.get('authUserID')})"
        )
        self._configure_proxy()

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
        """Return the next game-server request ID."""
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

    def _make_api_call(self, action: str, fields: dict[str, str]) -> dict | None:
        """Make a signed Web API request for any action."""
        query_params, form_data, url = self._build_api_request(action, fields)

        try:
            response = self.session.post(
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

    def _make_api_request(self, page_number: int) -> dict | None:
        """
        Make an API request to get games data.

        Args:
            page_number: Page number (1-based)

        Returns:
            JSON response data or None if request failed
        """
        return self._make_api_call("getGames", self._build_request_fields(page_number))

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

    def search_games_on_page(self, page_index: int) -> GameInfo | None:
        """
        Search for games on a specific page.

        Args:
            page_index: Index of the page to search (0-based)

        Returns:
            GameInfo object if suitable game found, None otherwise
        """
        if page_index >= self._get_page_count():
            self.logger.error(f"Page index {page_index} out of range")
            return None

        page_number = page_index + 1

        self.logger.debug(f"Searching page {page_number}...")

        response_data = self._make_api_request(page_number)
        if not response_data:
            return None

        games = self._extract_games_from_response(response_data)

        for game in games:
            if self._check_game_criteria(game):
                self.logger.info(f"Suitable game found: {game}")
                return game

        self.logger.debug(f"No suitable games found on page {page_number}")
        return None

    def find_game(self) -> GameInfo | None:
        """
        Search for a suitable game across all configured pages.

        Returns:
            GameInfo object if suitable game found, None otherwise
        """
        self.logger.debug("Starting game search...")

        for page_index in range(self._get_page_count()):
            game = self.search_games_on_page(page_index)
            if game:
                return game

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
    ) -> dict | None:
        """POST a signed action message to a game server, following redirects."""
        current_host = host
        for attempt in range(max_redirects + 1):
            url = self._game_server_url(current_host)
            message = self._build_game_server_message(game_id, fields)
            try:
                response = self.session.post(
                    url,
                    data=json.dumps(message),
                    headers={"Content-Type": "application/json"},
                    timeout=self.config["request_timeout"]
                )
                response.raise_for_status()
                data = response.json()
            except requests.exceptions.RequestException as e:
                self.logger.error(f"Game server request to {url} failed: {e}")
                return None
            except json.JSONDecodeError as e:
                self.logger.error(f"Failed to decode game server response from {url}: {e}")
                return None

            new_host = self._get_switch_server_host(data)
            if new_host:
                if attempt >= max_redirects:
                    self.logger.error("Too many game server redirects.")
                    return None
                self.logger.info(f"Game server redirected to {new_host}; retrying...")
                current_host = new_host
                continue
            return data
        return None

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

    def _request_initial_state(self, host: str, game_id: str) -> dict | None:
        """Request the initial game state from the game server."""
        lang = str(self.config["search_criteria"].get("lang", "en"))
        fields = {
            "@c": "ultshared.action.UltUpdateGameStateAction",
            "language": lang,
            "lastCallDuration": 0,
            "stateIDs": None,
            "tstamps": None,
        }
        data = self._game_server_request(host, game_id, fields)
        if not data:
            return None
        result = data.get("result")
        if isinstance(result, dict) and isinstance(result.get("states"), dict):
            return result
        self.logger.error(f"Failed to load game state: {self._describe_server_result(result)}")
        return None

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
        country_name
    ) -> tuple[dict | None, dict | None, str, bool]:
        """Find an available player profile using the ordered country choices.

        Choices can be a string/list with comma-separated names. Each name is
        tried in order until one is available. A '*' entry picks a random
        selectable country. Returns (profile, game_info, error, used_random).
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

        choices = self._parse_target_countries(country_name)
        if not choices:
            return None, game_info, "no target countries are configured.", False

        failures = []
        for choice in choices:
            if choice == "*":
                selectable = [
                    profile for profile in players.values()
                    if is_selectable(profile)
                ]
                if selectable:
                    return random.choice(selectable), game_info, "", True
                failures.append("'*' (no available country)")
                continue

            target = choice.casefold()
            matches = []
            for profile in players.values():
                if not isinstance(profile, dict):
                    continue
                names = (profile.get("nationName"), profile.get("defaultNationName"))
                if any(
                    isinstance(name, str) and name.strip().casefold() == target
                    for name in names
                ):
                    matches.append(profile)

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

    def join_and_select_country(self, game_id: str) -> JoinResult:
        """
        Join a game, activate it on its game server, and select the configured country.
        """
        criteria = self.config["search_criteria"]
        target_country_value = self.config.get("target_country", "United States")
        target_countries = self._parse_target_countries(target_country_value)
        has_wildcard = "*" in target_countries
        password = str(self.config.get("join_password", "") or "")

        self.logger.info(f"Joining game {game_id}...")
        joined, message = self._join_game_via_api(game_id, password)
        if not joined:
            self.logger.error(f"Could not join game {game_id}: {message}")
            return JoinResult(False, False, message=message)

        self.logger.info(f"Joined game {game_id}. Resolving game server...")
        host = self._get_game_server(game_id)
        if not host:
            return JoinResult(
                False,
                True,
                message=f"Joined game {game_id}, but could not find its game server."
            )

        self.logger.info(f"Activating game {game_id} on {host}...")
        response = self._game_server_request(host, game_id, self._activation_fields())
        if response is None:
            return JoinResult(
                False,
                True,
                message=f"Joined game {game_id}, but activation request failed."
            )

        result = response.get("result")
        if not self._is_integer_result(result):
            detail = self._describe_server_result(result)
            return JoinResult(
                False,
                True,
                message=f"Activation failed for game {game_id}: {detail}"
            )

        if result >= 0:
            self.logger.info(f"Game {game_id} activated (player ID {result}).")
            return JoinResult(
                True,
                True,
                player_id=result,
                message=f"Joined game {game_id} as player ID {result}."
            )

        if result != -6:
            detail = self.ACTIVATION_RESULT_MESSAGES.get(result, "Unknown error")
            self.logger.error(
                f"Activation rejected for game {game_id}: {detail} (code {result})"
            )
            return JoinResult(
                False,
                True,
                message=f"Activation rejected for game {game_id} (code {result}): {detail}"
            )

        self.logger.info(
            f"Country selection required for game {game_id}; loading game state..."
        )
        game_state = self._request_initial_state(host, game_id)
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
                )
            )

        profile, game_info, error, used_random = self._find_target_country(
            game_state, target_country_value
        )
        if profile is None:
            return JoinResult(
                False,
                True,
                message=f"Joined game {game_id}, but {error}"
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
        response = self._game_server_request(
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
                message=f"Country selection request failed for game {game_id}."
            )

        result = response.get("result")
        if not self._is_integer_result(result):
            detail = self._describe_server_result(result)
            return JoinResult(
                False,
                True,
                country=selected_country,
                message=f"Country selection failed for game {game_id}: {detail}"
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
                )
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
            )
        )

    def _fetch_ip_info(self) -> Optional[Tuple[str, str]]:
        """Return (public IP, country) from ifconfig.co using the configured proxy."""
        timeout = self.config["request_timeout"]
        try:
            response = self.session.get(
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

        # Fallback to the simple text endpoints.
        try:
            country_response = self.session.get(
                "https://ifconfig.co/country", timeout=timeout
            )
            country_response.raise_for_status()
            ip_response = self.session.get(
                "https://ifconfig.co/ip", timeout=timeout
            )
            ip_response.raise_for_status()
            country = country_response.text.strip() or "unknown"
            ip = ip_response.text.strip() or "unknown"
            return ip, country
        except requests.exceptions.RequestException as e:
            self.logger.error(f"IP check failed: {e}")
            return None

    def print_ip_info(self) -> bool:
        """Fetch and print this account's public IP/country.

        Returns True when the check succeeded (or is disabled), False when the
        public IP/country could not be verified.
        """
        if not self.config.get("ip_check", True):
            print(f"[{self.label}] IP check disabled.")
            return True

        info = self._fetch_ip_info()
        if info:
            ip, country = info
            print(f"[{self.label}] Public IP: {ip}  Country: {country}")
            self.logger.info(f"Public IP check: {ip} ({country})")
            return True

        print(f"[{self.label}] ⚠️ Could not verify the public IP/country.")
        self.logger.error("Could not verify the public IP/country.")
        return False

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
        print(f"[{self.label}] {message}")

    def _report_join_result(self, result: JoinResult) -> None:
        """Log and print the outcome of an account's join attempt."""
        if result.success:
            self.logger.info(result.message)
            print(f"\n✅ [{self.label}] JOINED GAME! ✅")
            print(result.message)
            return

        self.logger.error(f"Auto-join failed: {result.message}")
        print(f"\n❌ [{self.label}] Auto-join failed: {result.message}")
        if result.joined:
            self._print_manual_country_instruction()

    def run_continuous_search(self, joiners: list["ConflictNationsGameFinder"] | None = None):
        """
        Run continuous search until a suitable game is found.

        Only this (main) instance searches. When auto-join is enabled, the main
        account joins first, then every joiner config joins the same game and
        selects its own target country.
        """
        joiners = joiners or []
        criteria = self.config["search_criteria"]
        status_log_interval = float(self.config.get("status_log_interval", 30))
        status_line = _SearchStatusLine(self.logger, status_log_interval)
        started_at = time.monotonic()
        attempts = 0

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
                status_line.clear()
                attempts += 1
                game = self.find_game()
                if game:
                    self.logger.info(f"SUCCESS! Game found: {game}")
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
                        break

                    join_result = self.join_and_select_country(game.game_id)
                    self._report_join_result(join_result)
                    if not join_result.joined:
                        self.logger.info(
                            f"Could not join this game. Waiting {self.config['search_interval']} "
                            "seconds before retry..."
                        )
                        time.sleep(self.config["search_interval"])
                        continue

                    total = 1
                    successful = 1 if join_result.success else 0
                    for joiner in joiners:
                        total += 1
                        joiner_result = joiner.join_and_select_country(game.game_id)
                        joiner._report_join_result(joiner_result)
                        if joiner_result.success:
                            successful += 1

                    if joiners:
                        summary = (
                            f"{successful}/{total} accounts fully joined "
                            f"game {game.game_id}."
                        )
                        self.logger.info(summary)
                        print(f"\n{summary}")
                    break
                else:
                    elapsed = time.monotonic() - started_at
                    status_line.update(
                        f"Searching... waiting for a matching game "
                        f"(attempt {attempts}, elapsed {elapsed:.0f}s)"
                    )

                time.sleep(self.config["search_interval"])
        finally:
            status_line.clear()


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


def confirm_ip_checks(finders: list["ConflictNationsGameFinder"]) -> bool:
    """Print every account's IP/country, then ask for a single confirmation."""
    print("\n=== IP check ===")
    all_ok = True
    needs_confirm = False
    for finder in finders:
        info_ok = finder.print_ip_info()
        all_ok = all_ok and info_ok
        if (
            finder.config.get("ip_check", True)
            and finder.config.get("ip_check_confirm", True)
        ):
            needs_confirm = True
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
    try:
        answer = input(prompt).strip().casefold()
    except EOFError:
        return False
    return answer in ("y", "yes")


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Conflict of Nations Game Finder. The first config searches for games; "
            "additional configs join the same game."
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

    try:
        seen_paths = set()
        for path in config_paths:
            real_path = os.path.realpath(path)
            if real_path in seen_paths:
                raise ValueError(f"Duplicate config file: {path}")
            seen_paths.add(real_path)

        main_finder = ConflictNationsGameFinder(config_paths[0])
        joiner_configs = config_paths[1:]
        joiners = []
        if main_finder._auto_join_enabled():
            joiners = [
                ConflictNationsGameFinder(path, joiner=True)
                for path in joiner_configs
            ]
        elif joiner_configs:
            main_finder.logger.warning(
                "Joiner configs were provided but auto_join is disabled in the "
                "main config; they will not join."
            )

        if not confirm_ip_checks([main_finder] + joiners):
            print("Matchmaking cancelled.")
            return

        main_finder.run_continuous_search(joiners)
    except KeyboardInterrupt:
        print("\n\nSearch interrupted by user. Goodbye!")
    except Exception as e:
        print(f"An error occurred: {e}")
        logging.error(f"Unexpected error: {e}")


if __name__ == "__main__":
    main()
