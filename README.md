# confess

A small Python tool that watches the **Conflict of Nations** game list and grabs a matching game the moment it opens.

It polls the game's web API for a game with an exact title and enough open slots. When one shows up it can automatically join it and pick your preferred country — so you don't have to sit there refreshing.

## Features

- Exact-title search across multiple result pages
- Minimum open-slot threshold
- Optional auto-join, game activation and country selection
- Polling interval, timeouts and search settings in `config.json`
- Concurrent accounts and per-config proxies
- Optimized production build (`src/main.py`) with live dashboard/logging to `game_finder.log`

## Requirements

- Python 3.12+ (the installer sets up an isolated environment and installs dependencies; `uv sync` uses the version pinned in `pyproject.toml`)
- A logged-in Conflict of Nations session (you'll need the auth values from it)

## Install on Android (Termux)

Install [Termux](https://f-droid.org/packages/com.termux/) (use the F-Droid or GitHub build, not the outdated Play Store one), open it, and run this one-liner:

```bash
curl -fsSL https://raw.githubusercontent.com/gaaash/confess/master/install.sh | sh
```

The installer will:

1. Download the project into `~/confess`
2. Install Python (and `nano` if no editor is available) through `pkg` when needed
3. Create a virtual environment and install Python dependencies
4. Create `~/confess/config.json` from `sample-config.json` if it doesn't exist
5. Install the `confess` command into `$PREFIX/bin`

Then:

```bash
confess config   # select a config file to edit (or add/remove configs)
confess          # start the game finder using src/main.py
```

`confess config` opens an interactive menu where you can:

- Pick a numbered `config*.json` file to edit in your editor
- Press `a` to add a new config from `sample-config.json`
- Press `d` to remove a config file (with confirmation)
- Press `q` to quit

Config files live in `~/confess/` (`config.json` is the main config; extra `config*.json` files are auto-discovered as joiners). Fill in your auth values in `config.json` before starting.

To update an existing installation (your `config*.json` files are preserved):

```bash
curl -fsSL https://raw.githubusercontent.com/gaaash/confess/master/install.sh | sh
```

### Desktop install (Linux/macOS)

From a clone of the repository, run:

```bash
sh install.sh
```

This also installs the `confess` command (into `~/.local/bin`); make sure that directory is on your `PATH`.

## Quick start (from source)

```bash
git clone https://github.com/gaaash/confess.git
cd confess
uv sync
```

Create a `config.json` in the project root (it's gitignored) with your search criteria and auth values:

```json
{
  "base_url": "https://www.conflictnations.com/index.php",
  "request_timeout": 30,
  "search_interval": 1,
  "status_log_interval": 30,
  "proxy": "",
  "ip_check": true,
  "ip_check_confirm": true,
  "auto_join": false,
  "target_country": "United States",
  "join_password": "",
  "headers": {
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "user-agent": "Mozilla/5.0...",
    "x-requested-with": "XMLHttpRequest"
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
    "gameAuthTimestamp": "YOUR_CLIENT_AUTH_TSTAMP"
  },
  "pages": ["1", "2", "3", "4"]
}

```

The auth values come from the query string of the game client page in your browser (`uid`, `uberAuthTstamp`, `uberAuthHash`, `auth`, `authTstamp`). They expire, so refresh them if you start getting authentication errors.

Then run the optimized production build:

```bash
uv run python src/main.py
```

(Or install the launcher with `sh install.sh` and run `confess`.)

With `auto_join` enabled the tool joins the game, activates it and selects `target_country`. Leave it `false` to only get notified of matches. `target_country` can be a single name (`"United States"`), an ordered list tried one by one (`"South Korea, United States, Germany"`), or a list ending with `*` to fall back to a random available country (`"South Korea, United States, *"`). `"*"` alone picks a random available country.

The optional `proxy` field works with HTTP and SOCKS proxies and accepts `localhost` as well as IP addresses:

```json
"proxy": "socks5://localhost:1819"
```

Examples: `"http://localhost:10809"`, `"socks5://localhost:1819"`, `"socks5h://localhost:1819"`. PySocks is included in the project dependencies (`requests[socks]`). If you install dependencies manually with pip, run `pip install "requests[socks]"`.

### Multiple accounts

A single process can handle multiple config files. The **first** config is the main one and is the only one that searches for games. Additional configs join the same game as the main account and each selects its own `target_country`.

Run with explicit config files (main first):

```bash
uv run python src/main.py config.json config-sami.json
```

Or run with no arguments to use `config.json` as the main config and auto-discover any extra `config*.json` files next to it:

```bash
uv run python src/main.py
```

Each joiner config needs its own `authUserID`, `authHash`, `authTimestamp`, `gameAuth`, `gameAuthTimestamp`, `target_country`, and `join_password` (if needed). Search settings are only used from the main config. `auto_join` in the main config controls joining for all accounts. If the main account cannot join, no joiner is attempted and the search continues. If the main account joins, every joiner is attempted for that same game ID and a summary is printed. Each config's `proxy` is applied independently, and all account IP checks are printed together at startup followed by a single confirmation prompt.

## Disclaimer

This is an unofficial tool for educational use. Use it at your own risk and respect Conflict of Nations' terms of service. Never commit your `config.json` or auth tokens.
