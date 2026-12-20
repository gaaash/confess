# confess

A small Python tool that watches the **Conflict of Nations** game list and grabs a matching game the moment it opens.

It polls the game's web API for a game with an exact title and enough open slots. When one shows up it can automatically join it and pick your preferred country — so you don't have to sit there refreshing.

## Features

- Exact-title search across multiple result pages
- Minimum open-slot threshold
- Optional auto-join, game activation and country selection
- Polling interval, timeouts and search settings in `config.json`
- Logs to `game_finder.log`

## Requirements

- Python 3.15+
- A logged-in Conflict of Nations session (you'll need the auth values from it)

## Quick start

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
  "auto_join": false,
  "target_country": "United States",
  "join_password": "",
  "headers": {
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "user-agent": "Mozilla/5.0 ...",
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

Then run:

```bash
uv run python src/main.py
```

With `auto_join` enabled the tool joins the game, activates it and selects `target_country`. Leave it `false` to only get notified of matches.

## Documentation

Full details on the API flow, game-server messages, country selection and error codes are in [doc.md](doc.md).

## Disclaimer

This is an unofficial tool for educational use. Use it at your own risk and respect Conflict of Nations' terms of service. Never commit your `config.json` or auth tokens.
