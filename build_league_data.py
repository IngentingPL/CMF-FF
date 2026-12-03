"""
Buduje data/league-data.js z plików JSON w folderze data/.

`index.html` czyta ten bundle przez `window.__LEAGUE_DATA__` (działa też przy
otwieraniu strony przez file://). Pliki JSON są źródłem prawdy, więc bundle
trzeba przebudować po KAŻDEJ aktualizacji danych (również wywołuje go
fetch_league.py na końcu swojego działania).
"""
import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
KEYS = (
    "standings", "matchups", "draft", "rosters",
    "franchises", "playoffs", "trivia", "rivalries",
)


def build_bundle(data_dir=DATA_DIR):
    """Zapisuje bundle i zwraca ścieżkę do niego."""
    payload = {
        key: json.loads((data_dir / f"{key}.json").read_text(encoding="utf-8"))
        for key in KEYS
    }
    out = data_dir / "league-data.js"
    out.write_text(
        "window.__LEAGUE_DATA__ = "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        + ";",
        encoding="utf-8",
    )
    return out


if __name__ == "__main__":
    print(f"Zapisano {build_bundle()}")
