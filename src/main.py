"""
Conflict of Nations Game Finder

A professional tool for automatically finding available games in Conflict of Nations
that match specific criteria. When auto-join is enabled, it also joins the found game
and selects the configured country (United States by default).

Author: yubunus
Version: 1.1.0
"""

import requests
import time
import json
import base64
import hashlib
import logging
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass
from urllib.parse import quote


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
    player_id: Optional[int] = None
    country: Optional[str] = None
    message: str = ""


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

    def __init__(self, config_path: str = "config.json"):
        """
        Initialize the game finder with configuration.

        Args:
            config_path: Path to the configuration file
        """
        self.config = self._load_config(config_path)
        criteria = self.config["search_criteria"]
        if not criteria.get("authHash"):
            raise ValueError(
                "Missing 'authHash' in search_criteria. Copy the 'uberAuthHash' "
                "value from your logged-in Conflict of Nations URL into "
                "config.json as 'authHash', along with a matching fresh "
                "'authTimestamp' (uberAuthTstamp) and 'authUserID' (uid)."
            )
        if self._auto_join_enabled():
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

        # Set up logging
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler('game_finder.log'),
                logging.StreamHandler()
            ]
        )
        self.logger = logging.getLogger(__name__)

    def _auto_join_enabled(self) -> bool:
        """Return True when automatic join and country selection is enabled."""
        return bool(self.config.get("auto_join", False))

    def _next_request_id(self) -> int:
        """Return the next game-server request ID."""
        self._request_counter += 1
        return self._request_counter

    def _load_config(self, config_path: str) -> Dict:
        """Load configuration from JSON file."""
        try:
            with open(config_path, 'r') as f:
                return json.load(f)
        except FileNotFoundError:
            raise FileNotFoundError(f"Configuration file '{config_path}' not found. Please create it first.")
        except json.JSONDecodeError:
            raise ValueError(f"Invalid JSON in configuration file '{config_path}'.")

    def _build_request_fields(self, page_number: int) -> Dict[str, str]:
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

    def _with_auth_fields(self, fields: Dict[str, str]) -> Dict[str, str]:
        """Append Web API authentication fields in the client's order."""
        criteria = self.config["search_criteria"]
        request_fields = dict(fields)
        request_fields["authTstamp"] = str(criteria["authTimestamp"])
        request_fields["authUserID"] = str(criteria["authUserID"])
        request_fields["source"] = self.SOURCE
        return request_fields

    @staticmethod
    def _sign_request(action: str, fields: Dict[str, str], auth_hash: str) -> str:
        """
        Compute the API request hash the same way the game client does:
        sha1(api_key + action + raw_params_string + uber_auth_hash).
        """
        raw_params = "&".join(f"{key}={value}" for key, value in fields.items())
        payload = f"ingameCon{action}{raw_params}{auth_hash}"
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()

    def _build_request_data(self, fields: Dict[str, str]) -> str:
        """URL-encode and base64-encode the request fields."""
        # encodeURIComponent-compatible encoding (spaces -> %20, parens kept)
        safe = "-_.!~*'()"
        data_string = "&".join(
            f"{quote(str(key), safe='')}={quote(str(value), safe=safe)}"
            for key, value in fields.items()
        )
        return base64.b64encode(data_string.encode("utf-8")).decode("ascii")

    def _build_api_request(self, action: str, fields: Dict[str, str]) -> Tuple[Dict, Dict, str]:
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

    def _build_request_params(self, page_number: int) -> Tuple[Dict, Dict, str]:
        """
        Build request parameters for the game search API call.

        Args:
            page_number: Page number (1-based)

        Returns:
            Tuple of (query_params, form_data, url)
        """
        return self._build_api_request("getGames", self._build_request_fields(page_number))

    def _make_api_call(self, action: str, fields: Dict[str, str]) -> Optional[Dict]:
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
            if data.get("resultCode") == -18:
                self.logger.error(
                    "Authentication failed: your authHash/authTimestamp are expired "
                    "or invalid. Copy fresh uberAuthHash, uberAuthTstamp and uid "
                    "values from a logged-in browser session into config.json."
                )
            return data

        except requests.exceptions.RequestException as e:
            self.logger.error(f"API request '{action}' failed: {e}")
            return None
        except json.JSONDecodeError as e:
            self.logger.error(f"Failed to decode JSON response for '{action}': {e}")
            return None

    def _make_api_request(self, page_number: int) -> Optional[Dict]:
        """
        Make an API request to get games data.

        Args:
            page_number: Page number (1-based)

        Returns:
            JSON response data or None if request failed
        """
        return self._make_api_call("getGames", self._build_request_fields(page_number))

    def _extract_games_from_response(self, response_data: Dict) -> List[GameInfo]:
        """
        Extract game information from API response.

        Args:
            response_data: JSON response from the API

        Returns:
            List of GameInfo objects
        """
        games = []

        if "result" not in response_data or "games" not in response_data["result"]:
            error_msg = response_data.get('resultMessage', 'Unknown error')
            self.logger.warning(f"No games found in response: {error_msg}")
            return games

        for game in response_data["result"]["games"]:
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

    def search_games_on_page(self, page_index: int) -> Optional[GameInfo]:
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

        self.logger.info(f"Searching page {page_number}...")

        response_data = self._make_api_request(page_number)
        if not response_data:
            return None

        games = self._extract_games_from_response(response_data)

        for game in games:
            if self._check_game_criteria(game):
                self.logger.info(f"Suitable game found: {game}")
                return game

        self.logger.info(f"No suitable games found on page {page_number}")
        return None

    def find_game(self) -> Optional[GameInfo]:
        """
        Search for a suitable game across all configured pages.

        Returns:
            GameInfo object if suitable game found, None otherwise
        """
        self.logger.info("Starting game search...")

        for page_index in range(self._get_page_count()):
            game = self.search_games_on_page(page_index)
            if game:
                return game

        self.logger.info("No suitable games found across all pages")
        return None

    def _join_game_via_api(self, game_id: str, password: str = "") -> Tuple[bool, str]:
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

    def _get_game_server(self, game_id: str) -> Optional[str]:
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

    def _build_game_server_message(self, game_id: str, fields: Dict) -> Dict:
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
    def _get_switch_server_host(data: Dict) -> Optional[str]:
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
        fields: Dict,
        max_redirects: int = 3
    ) -> Optional[Dict]:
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
    ) -> Dict:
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

    def _request_initial_state(self, host: str, game_id: str) -> Optional[Dict]:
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

    def _find_target_country(
        self,
        game_state: Dict,
        country_name: str
    ) -> Tuple[Optional[Dict], Optional[Dict], str]:
        """Find an available player profile for the requested country."""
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
            return None, game_info, "game state did not contain player information."

        players = player_state.get("players", {})
        target = country_name.strip().casefold()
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
            return None, game_info, f"country '{country_name}' was not found in the game."

        team_settings = game_info.get("teamSettings") if game_info else None
        for profile in matches:
            if not profile.get("available") or profile.get("taken"):
                continue
            if profile.get("nativeComputer") and team_settings != 2:
                continue
            return profile, game_info, ""

        return (
            None,
            game_info,
            f"country '{country_name}' is not available (it may already be taken)."
        )

    @staticmethod
    def _selected_team_id_for_country(profile: Dict, game_info: Optional[Dict]) -> int:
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
        target_country = str(self.config.get("target_country", "United States"))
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
            return JoinResult(
                False,
                True,
                message=(
                    f"Joined game {game_id}, but could not load game state to "
                    f"select {target_country}."
                )
            )

        profile, game_info, error = self._find_target_country(game_state, target_country)
        if profile is None:
            return JoinResult(
                False,
                True,
                message=f"Joined game {game_id}, but {error}"
            )

        player_id = int(profile.get("playerID"))
        selected_team_id = self._selected_team_id_for_country(profile, game_info)
        self.logger.info(
            f"Selecting {target_country} (player ID {player_id}, team ID {selected_team_id})..."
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
                country=target_country,
                message=f"Country selection request failed for game {game_id}."
            )

        result = response.get("result")
        if not self._is_integer_result(result):
            detail = self._describe_server_result(result)
            return JoinResult(
                False,
                True,
                country=target_country,
                message=f"Country selection failed for game {game_id}: {detail}"
            )

        if result >= 0:
            self.logger.info(
                f"Joined game {game_id} and selected {target_country} "
                f"(player ID {result})."
            )
            return JoinResult(
                True,
                True,
                player_id=result,
                country=target_country,
                message=(
                    f"Joined game {game_id} and selected {target_country} "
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
            country=target_country,
            message=(
                f"Country selection rejected for game {game_id} "
                f"(code {result}): {detail}"
            )
        )

    def run_continuous_search(self):
        """
        Run continuous search until a suitable game is found.
        """
        self.logger.info("Starting continuous game search...")

        while True:
            game = self.find_game()
            if game:
                self.logger.info(f"SUCCESS! Game found: {game}")
                print(f"\n🎉 GAME FOUND! 🎉")
                print(f"Game ID: {game.game_id}")
                print(f"Title: {game.title}")
                print(f"Open Slots: {game.open_slots}")

                if not self._auto_join_enabled():
                    break

                join_result = self.join_and_select_country(game.game_id)
                if join_result.success:
                    self.logger.info(join_result.message)
                    print(f"\n✅ JOINED GAME! ✅")
                    print(join_result.message)
                    break

                self.logger.error(f"Auto-join failed: {join_result.message}")
                print(f"\n❌ Auto-join failed: {join_result.message}")
                if join_result.joined:
                    self.logger.error(
                        "The account is joined to this game, but automatic country "
                        "selection did not finish. Stopping search so you can choose "
                        "a country manually."
                    )
                    print(
                        "The account is joined to this game, but automatic country "
                        "selection did not finish. Choose a country manually in the game."
                    )
                    break

                self.logger.info(
                    f"Could not join this game. Waiting {self.config['search_interval']} "
                    "seconds before retry..."
                )
            else:
                self.logger.info(
                    f"No games found. Waiting {self.config['search_interval']} "
                    "seconds before retry..."
                )

            time.sleep(self.config["search_interval"])


def main():
    try:
        finder = ConflictNationsGameFinder()
        finder.run_continuous_search()
    except KeyboardInterrupt:
        print("\n\nSearch interrupted by user. Goodbye!")
    except Exception as e:
        print(f"An error occurred: {e}")
        logging.error(f"Unexpected error: {e}")


if __name__ == "__main__":
    main()
