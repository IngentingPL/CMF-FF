"""
fetch_league.py – pobiera pełną historię tabeli wyników ligi ESPN Fantasy Football
(League ID: 58995) i zapisuje do plików JSON: standings, matchups, rosters,
draft, franchises oraz playoffs (drabinka playoffów ze surowego API).

Przed uruchomieniem ustaw zmienne środowiskowe (dla lat prywatnych 2012–2018):
    SWID="..." ESPN_S2="..." python fetch_league.py

UWAGA: SWID i ESPN_S2 to prywatne dane sesji ESPN – NIGDY nie zapisuj ich
w kodzie ani nie commituj do repozytorium.
"""
# os – do odczytu zmiennych środowiskowych (SWID, ESPN_S2)
# json – do zapisu wyników w formacie JSON
# pathlib.Path – do tworzenia folderów i ścieżek plików
# datetime.date – do dynamicznego ustalenia bieżącego roku (zamiast sztywnego limitu)
import json
import os
from datetime import date
from pathlib import Path

# ftfy naprawia zepsute kodowanie znaków w danych z ESPN API
# (np. "ZambrÃ³w" → "Zambrów" — double-encoded UTF-8 w starszych sezonach).
# Stosujemy _clean_text() przy każdym odczycie tekstu z API, więc wszystkie
# pliki JSON (standings, matchups, rosters, draft, franchises) są od razu czyste.
import ftfy

# Importujemy klasę League z biblioteki espn-api
from espn_api.football import League

# requests – tylko do surowego zapytania o playoffy (build_playoffs).
# espn-api nie udostępnia pola playoffTierType, więc drabinkę czytamy
# bezpośrednio z JSON API.
import requests

# Bundle league-data.js używany przez index.html (również przez file://)
from build_league_data import build_bundle


def _clean_text(text):
    """Naprawia zepsute kodowanie znaków (np. double-encoded UTF-8) w tekście z ESPN API."""
    if not isinstance(text, str):
        return text
    return ftfy.fix_text(text)

# ---------------------------------------------------------------------------
# KONFIGURACJA: zakresy lat – prywatne (wymagają autoryzacji) i publiczne
# ---------------------------------------------------------------------------
LEAGUE_ID = 58995                              # niezmienne ID naszej ligi
# Lata, w których liga była prywatna – dostęp tylko z SWID + ESPN_S2
PRIVATE_YEARS = list(range(2012, 2019))        # 2012, 2013, ..., 2018
# Lata, w których liga jest już publiczna – nie potrzeba logowania.
# Dynamiczny górny limit: bieżący rok (zamiast sztywnego 2025), więc w przyszłych
# latach skrypt automatycznie pobierze nowe sezony bez ręcznej łatki.
PUBLIC_YEARS = list(range(2019, date.today().year + 1))  # 2019, 2020, ..., bieżący rok


def _get_owner_name(team):
    """Wyciąga imię i nazwisko właściciela z obiektu drużyny ESPN.

    Preferuje firstName + lastName z owners[0]. Jeśli którekolwiek jest puste
    lub nie istnieje, używa displayName jako fallbacku. Jeśli owners w ogóle
    nie istnieje, zwraca None.
    """
    try:
        owner = team.owners[0]
        first = (owner.get("firstName") or "").strip()
        last = (owner.get("lastName") or "").strip()
        if first or last:
            return f"{first} {last}".strip()
        return (owner.get("displayName") or "").strip() or None
    except (AttributeError, IndexError, TypeError):
        return None


def _get_owner_id(team):
    """Zwraca stabilny identyfikator właściciela (ESPN UUID) lub None."""
    try:
        return team.owners[0]["id"]
    except (AttributeError, IndexError, TypeError, KeyError):
        return None


def fetch_year_standings(league_id, year, swid=None, espn_s2=None):
    """Łączy się z ligą ESPN dla danego roku i zwraca listę statystyk drużyn.

    Każda drużyna to słownik (dict) z kluczami:
        team_name, team_id, owner_id, owner_name,
        wins, losses, ties, points_for, points_against

    Jeśli podano swid i espn_s2, używa ich do autoryzacji (potrzebne
    dla prywatnych sezonów 2012–2018). W przeciwnym razie łączy się
    anonimowo (dla publicznych sezonów 2019+).
    """
    # Tworzymy słownik z argumentami – tylko te, które faktycznie przekazano
    kwargs = {"league_id": league_id, "year": year}
    if swid and espn_s2:
        kwargs["swid"] = swid
        kwargs["espn_s2"] = espn_s2

    # Łączymy się z ESPN – League() wykonuje zapytanie HTTP
    league = League(**kwargs)

    # Budujemy listę wyników: dla każdej drużyny zapisujemy jej statystyki
    teams_data = []
    for team in league.teams:
        # final_standing = miejsce w klasyfikacji KOŃCOWEJ (po playoffach), 1 = mistrz.
        # Nie wszystkie sezony/API zwracają to pole — na wszelki wypadek try/except.
        try:
            final_standing = team.final_standing
        except AttributeError:
            final_standing = None

        teams_data.append({
            "team_name": _clean_text(team.team_name),
            "team_id": team.team_id,
            "owner_id": _get_owner_id(team),
            "owner_name": _get_owner_name(team),
            "wins": team.wins,
            "losses": team.losses,
            "ties": team.ties,
            "points_for": team.points_for,
            "points_against": team.points_against,
            "final_standing": final_standing,
        })

    return teams_data


def fetch_year_matchups(league_id, year, swid=None, espn_s2=None):
    """Pobiera wyniki wszystkich meczów tygodniowych dla danego roku.

    Sprawdza tygodnie 1–18 po kolei. Jeśli dla danego tygodnia nie ma
    żadnych meczów (sezon się jeszcze nie zaczął lub już się skończył),
    przerywa pętlę i przechodzi do kolejnego roku.

    DODATKOWO: jeśli WSZYSTKIE mecze w tygodniu mają home_score == 0 ORAZ
    away_score == 0, traktujemy to jako "tydzień jeszcze nierozegrany"
    (harmonogram bez wyników) i przerywamy pętlę. Różnica:
      - Brak odpowiedzi (pusta lista) = sezon się nie zaczął lub skończył.
      - Odpowiedź z zerami = mecze zaplanowane, ale jeszcze nie rozegrane.
    W obu przypadkach zatrzymujemy pobieranie dla tego roku.

    DODATKOWY CHECK (tylko na granicy trwającego sezonu):
    Zanim zaakceptujemy tydzień jako ostateczny, sprawdzamy surowe API
    (view=mMatchup) czy któryś mecz ma winner == 'UNDECIDED' (w trakcie).
    Jeśli tak – filtrujemy te mecze i zapisujemy tylko rozstrzygnięte.
    Jeśli po filtracji tydzień jest pusty – traktujemy jak pustkę.
    Jeśli usunięto jakiekolwiek mecze – to ostatni zapisany tydzień.

    Zwraca słownik: klucz = numer tygodnia (str), wartość = lista meczów.
    Każdy mecz to słownik z kluczami:
        home_team, home_score, away_team, away_score
    """
    # Tworzymy obiekt ligi (tak samo jak przy standings, ale będziemy
    # na nim wywoływać .scoreboard() zamiast iterować po .teams)
    kwargs = {"league_id": league_id, "year": year}
    if swid and espn_s2:
        kwargs["swid"] = swid
        kwargs["espn_s2"] = espn_s2

    league = League(**kwargs)

    # Słownik na wyniki wszystkich tygodni w tym roku
    weeks_data = {}

    # NFL regular season ma maksymalnie 18 tygodni – sprawdzamy każdy
    for week in range(1, 19):
        try:
            # scoreboard(week=N) zwraca listę obiektów Matchup dla danego tygodnia
            matchups = league.scoreboard(week=week)

            # Jeśli lista jest pusta – sezon się skończył, wychodzimy z pętli tygodni
            if not matchups:
                break

            # Sprawdzamy czy WSZYSTKIE mecze mają home_score == 0 i away_score == 0.
            # ESPN zwraca zaplanowane mecze z wynikami 0-0 przed ich rozegraniem.
            # Traktujemy to jak brak danych – przerywamy pętlę dla tego roku.
            all_zeros = all(
                match.home_score == 0 and match.away_score == 0
                for match in matchups
            )
            if all_zeros:
                break

            # --- DODATKOWY CHECK: surowe API dla meczów w trakcie ---
            # Ten check robimy TYLKO dla tygodnia, który przeszedł powyższe filtry
            # (czyli w praktyce tylko dla ostatniego, granicznego tygodnia sezonu).
            # Pobieramy z surowego API listę meczów z winner == 'UNDECIDED'
            undecided_pairs = _get_undecided_team_pairs(year, week, swid=swid, espn_s2=espn_s2)

            # Przetwarzamy każdy mecz – zapisujemy nazwy drużyn i ich wyniki
            # ale pomijamy te z winner == 'UNDECIDED'
            week_matchups = []
            removed_count = 0

            for match in matchups:
                # Sprawdzamy czy ten mecz jest UNDECIDED w surowym API
                # Porównujemy po parze (home_team_id, away_team_id)
                home_id = match.home_team.team_id
                away_id = match.away_team.team_id
                team_pair = (home_id, away_id)

                if team_pair in undecided_pairs:
                    # Mecz w trakcie – pomijamy
                    removed_count += 1
                    continue

                week_matchups.append({
                    "home_team": _clean_text(match.home_team.team_name),
                    "home_score": match.home_score,
                    "away_team": _clean_text(match.away_team.team_name),
                    "away_score": match.away_score,
                })

            # Jeśli PO usunięciu UNDECIDED tydzień jest pusty – traktujemy jak pustkę
            if not week_matchups:
                break

            # Zapisujemy wyniki tygodnia pod kluczem tekstowym (np. "1", "2", ...)
            weeks_data[str(week)] = week_matchups

            # Jeśli usunięto jakiekolwiek mecze (był choć jeden UNDECIDED),
            # to jest ostatni zapisany tydzień – nie próbujemy kolejnych
            if removed_count > 0:
                break

        except Exception:
            # Błąd przy danym tygodniu – przerywamy tylko pętlę tygodni
            # (nie cały skrypt), bo sezon mógł mieć mniej tygodni
            break

    return weeks_data


def fetch_year_rosters(league_id, year, swid=None, espn_s2=None):
    """Pobiera składy drużyn (rostery) dla danego roku.

    Dla każdej drużyny w lidze pobiera listę zawodników z team.roster
    (atrybut wypełniany automatycznie przy tworzeniu obiektu League).
    Każdy zawodnik to słownik z kluczami: name, position, proTeam.

    Zwraca listę słowników: [{"team_name": "...", "players": [...]}, ...].
    Jeśli roster danej drużyny jest pusty, lista players będzie pusta.
    """
    # Budujemy argumenty dla konstruktora League – auth tylko jeśli podano
    kwargs = {"league_id": league_id, "year": year}
    if swid and espn_s2:
        kwargs["swid"] = swid
        kwargs["espn_s2"] = espn_s2

    league = League(**kwargs)

    # Dla każdej drużyny zbieramy jej roster
    teams_rosters = []
    for team in league.teams:
        # team.roster to lista obiektów Player z biblioteki espn-api
        players = []
        for player in team.roster:
            players.append({
                "name": _clean_text(player.name),
                "position": player.position,
                "proTeam": player.proTeam,
            })
        teams_rosters.append({
            "team_name": _clean_text(team.team_name),
            "players": players,
        })

    return teams_rosters


def fetch_year_draft(league_id, year, swid=None, espn_s2=None):
    """Pobiera wyniki draftu: kto kogo wybrał w której rundzie.

    league.draft to lista obiektów BasePick — wypełniana automatycznie
    przy konstrukcji League (jeśli draft się odbył). Jeśli liga nie ma
    jeszcze draftu (np. sezon przed draftem), lista będzie pusta.

    Zwraca listę słowników: [{"round_num": N, "round_pick": N,
    "player_name": "...", "team_name": "..."}, ...].
    """
    # Budujemy argumenty dla League – auth tylko jeśli podano
    kwargs = {"league_id": league_id, "year": year}
    if swid and espn_s2:
        kwargs["swid"] = swid
        kwargs["espn_s2"] = espn_s2

    league = League(**kwargs)

    # league.draft: lista BasePick (round_num, round_pick, playerName, team)
    picks = []
    for pick in league.draft:
        picks.append({
            "round_num": pick.round_num,
            "round_pick": pick.round_pick,
            "player_name": _clean_text(pick.playerName),
            "team_name": _clean_text(pick.team.team_name),
        })

    return picks


# ---------------------------------------------------------------------------
# RĘCZNE WYJĄTKI – oparte na wiedzy o lidze, a nie wykryte automatycznie.
# Używane przez build_franchises() i build_rivalries().
#
# (1) MANUAL_OWNER_MERGES: jedna osoba grała na dwóch różnych kontach
#     ESPN (różne owner_id), więc jej sezony mają iść do JEDNEJ franczyzy.
#     Edinburgh Yer Maws i Madison Bumgarners to ta sama osoba.
# (2) TEAM_NAME_ALIASES: literówka/wariant nazwy w źródle ESPN (ten sam
#     owner_id), nie faktyczna zmiana nazwy. Po zamianie istniejąca logika
#     "bez duplikatów pod rząd" sama usunie powtórzenie.
# ---------------------------------------------------------------------------
MANUAL_OWNER_MERGES = {
    "{3AA0BC31-A484-4C48-A0BC-31A4843C4868}":  # Edinburgh Yer Maws
    "{4F1095CC-1DCD-427C-9095-CC1DCDE27C08}",   # Madison Bumgarners
}
TEAM_NAME_ALIASES = {
    "Zambrow Bears": "Zambrów Bears",
}


def build_franchises(all_standings):
    """Buduje historię franczyz z danych standings (już w pamięci).

    Grupuje drużyny po stabilnym owner_id (ESPN UUID), więc zmiany team_id
    ani team_name nie rozbijają franczyzy. Dla każdej franczyzy zbiera:
      - listę sezonów (posortowaną rosnąco)
      - wszystkie nazwy drużyny w kolejności chronologicznej,
        bez Powtórzeń pod rząd (np. "Minsk Maz Old Goats" -> "MMz Old Goats")
      - aktualną (ostatnią) nazwę
      - sumaryczne statystyki (wins, losses, ties, PF, PA)

    Drużyny bez owner_id są pomijane (nie da się ich przypisać do franczyzy).
    """
    # Grupujemy sezony po owner_id (najpierw scalenie kont wg MANUAL_OWNER_MERGES,
    # zdefiniowanego na poziomie modułu – używa go też build_rivalries())
    # final_standing może być None – None != 1, więc nie przeszkadza w liczeniu.
    by_owner = {}  # owner_id -> lista (year, team_name, w, l, t, pf, pa, final_standing)
    for year_str, teams in sorted(all_standings.items(), key=lambda x: int(x[0])):
        year = int(year_str)
        for team in teams:
            oid = team.get("owner_id")
            if not oid:
                continue
            oid = MANUAL_OWNER_MERGES.get(oid, oid)
            if oid not in by_owner:
                by_owner[oid] = []
            by_owner[oid].append((
                year,
                team["team_name"],
                team["wins"],
                team["losses"],
                team["ties"],
                team["points_for"],
                team["points_against"],
                team.get("final_standing"),
            ))

    # Budujemy obiekty franczyz
    franchises = []
    for oid, seasons in by_owner.items():
        seasons_sorted = sorted(seasons, key=lambda s: s[0])

        # Lata
        years_list = [s[0] for s in seasons_sorted]

        # Nazwy chronologicznie, bez duplikatów pod rząd
        # (najpierw alias literówek z TEAM_NAME_ALIASES)
        names_list = []
        for s in seasons_sorted:
            name = TEAM_NAME_ALIASES.get(s[1], s[1])
            if not names_list or names_list[-1] != name:
                names_list.append(name)

        current_name = names_list[-1] if names_list else ""
        previous_names = names_list[:-1] if len(names_list) > 1 else []

        # Sumy statystyk
        total_wins = sum(s[2] for s in seasons_sorted)
        total_losses = sum(s[3] for s in seasons_sorted)
        total_ties = sum(s[4] for s in seasons_sorted)
        total_pf = round(sum(s[5] for s in seasons_sorted), 2)
        total_pa = round(sum(s[6] for s in seasons_sorted), 2)

        # Mistrzostwa: liczba sezonów, w których final_standing == 1
        # final_standing może być None (dla starych lat/braku danych); None != 1 → OK.
        championships = sum(1 for s in seasons_sorted if s[7] == 1)

        # Najlepszy/najgorszy sezon franczyzy.
        # Dla każdego sezonu liczymy win_rate (remis = 0.5 wygranej; 0, gdy
        # brak meczów) oraz point_diff, a potem wybieramy max/min po kluczu-
        # -krotce (win_rate, point_diff) – przy remisie win_rate decyduje
        # point_diff. team_name to nazwa z TEGO roku (s[1]), nie current_name.
        def _season_stats(s):
            games = s[2] + s[3] + s[4]
            win_rate = (s[2] + 0.5 * s[4]) / games if games > 0 else 0
            return {
                "year": s[0],
                "team_name": TEAM_NAME_ALIASES.get(s[1], s[1]),
                "wins": s[2],
                "losses": s[3],
                "ties": s[4],
                "win_rate": round(win_rate * 100, 1),  # procenty, 1 miejsce po przecinku
                "points_for": round(s[5], 2),
                "points_against": round(s[6], 2),
            }

        # Klucz do max/min: najpierw win_rate, przy remisie – point_diff
        def _season_key(s):
            games = s[2] + s[3] + s[4]
            win_rate = (s[2] + 0.5 * s[4]) / games if games > 0 else 0
            return (win_rate, s[5] - s[6])

        best_season = _season_stats(max(seasons_sorted, key=_season_key))
        worst_season = _season_stats(min(seasons_sorted, key=_season_key))

        # Owner name — bierzemy z pierwszego sezonu, który go ma
        owner_name = ""
        for year_str in sorted(all_standings.keys(), key=int):
            for team in all_standings[year_str]:
                if team.get("owner_id") == oid and team.get("owner_name"):
                    owner_name = team["owner_name"]
                    break
            if owner_name:
                break

        franchises.append({
            "owner_id": oid,
            "owner_name": owner_name,
            "current_name": current_name,
            "previous_names": previous_names,
            "all_names": names_list,  # pełna lista chronologiczna bez duplikatów pod rząd
            "seasons": years_list,
            "total_wins": total_wins,
            "total_losses": total_losses,
            "total_ties": total_ties,
            "total_pf": total_pf,
            "total_pa": total_pa,
            "championships": championships,
            "best_season": best_season,
            "worst_season": worst_season,
        })

    # 3-poziomowe sortowanie:
    #   1. Liczba sezonów malejąco (najdłużej grający pierwsi)
    #   2. Rok dołączenia rosnąco (wcześniej dołączeni wyżej)
    #   3. Win ratio malejąco (lepszy bilans wyżej)
    def sort_key(f):
        seasons_count = len(f['seasons'])
        join_year = min(f['seasons'])
        total_games = f['total_wins'] + f['total_losses'] + f['total_ties']
        win_ratio = (f['total_wins'] + 0.5 * f['total_ties']) / total_games if total_games > 0 else 0
        return (-seasons_count, join_year, -win_ratio)

    franchises.sort(key=sort_key)
    return franchises


# ---------------------------------------------------------------------------
# CIEKAWOSTKI (trivia) – 10 statystyk liczonych WYŁĄCZNIE z danych już
# pobranych i trzymanych w pamięci (all_standings, franchises, all_matchups).
# Żadnych nowych zapytań do ESPN. Przy remisie wybieramy pierwszego kandydata
# i logujemy remis w konsoli ([REMIS]) – wybór jest wtedy dowolny.
# ---------------------------------------------------------------------------


def build_rivalries(all_standings, all_matchups, all_playoffs, franchises):
    """Buduje bilanse H2H każdej franczyzy przeciwko wszystkim przeciwnikom,
    rozdzielone na sezon zasadniczy (reg_*) i playoffy (po_*).

    To uogólnienie na wszystkie 19 franczyz zweryfikowanej logiki z
    diagnose_lublin_split.py (tam policzonej tylko dla Lublin Gnagare):
      - strony meczu identyfikujemy po owner_id, rozdzielanym przez team_name
        w standings.json DANEGO roku (z fallbackiem TEAM_NAME_ALIASES);
      - sezon zasadniczy: matchups.json, ALE jeśli dany rok ma rundy
        playoffowe, tygodnie >= matchup_period pierwszej rundy są POMIJANE
        (to duplikaty bracketów, które żyją w playoffs.json); rok bez rund
        (np. 2022) liczy WSZYSTKIE tygodnie jako zasadnicze;
      - playoffy: playoffs.json, wszystkie rundy i tier-y (WINNERS_BRACKET
        i konsolacyjne) – liczy się każdy realnie rozegrany mecz;
      - wynik doliczany symetrycznie do opponents OBU franczyz.

    Zwraca {owner_id: {"team_name": ..., "opponents": [...]}}.
    """
    years = sorted({int(y) for y in set(all_standings) | set(all_matchups) | set(all_playoffs)})

    # 1) mapa team_name -> owner_id per rok (aliasy nazw + scalenie kont)
    year_map = {}
    for y in years:
        m = {}
        for team in all_standings.get(str(y), []):
            if team.get("owner_id"):
                name = TEAM_NAME_ALIASES.get(team["team_name"], team["team_name"])
                m[name] = MANUAL_OWNER_MERGES.get(team["owner_id"], team["owner_id"])
        year_map[y] = m

    # 2) start playoffów per rok – tylko jako kalendarz tygodni, nie źródło gier
    min_po = {}
    for y in years:
        rounds = all_playoffs.get(str(y), {}).get("rounds", [])
        min_po[y] = min((r["matchup_period"] for r in rounds), default=None)

    # 3) liczymy reg[oid][opp] = [w, l, t] i po[oid][opp] = [w, l, t]
    def add(rec, a, b, res):
        e = rec.setdefault(a, {}).setdefault(b, [0, 0, 0])
        e[res] += 1

    reg, po = {}, {}
    for y in years:
        sy = str(y)
        # Sezon zasadniczy (matchups.json) – z pominięciem tygodni bracketowych
        for w, gs in all_matchups.get(sy, {}).items():
            if min_po[y] is not None and int(w) >= min_po[y]:
                continue
            for g in gs:
                a = year_map[y].get(TEAM_NAME_ALIASES.get(g["home_team"], g["home_team"]))
                b = year_map[y].get(TEAM_NAME_ALIASES.get(g["away_team"], g["away_team"]))
                if not a or not b or a == b:
                    continue
                res = 0 if g["home_score"] > g["away_score"] else \
                      1 if g["home_score"] < g["away_score"] else 2
                add(reg, a, b, res)          # perspektywa gospodarza
                add(reg, b, a, 1 - res if res != 2 else 2)  # perspektywa gościa
        # Playoffy (playoffs.json) – wszystkie rundy i tier-y
        for rnd in all_playoffs.get(sy, {}).get("rounds", []):
            for g in rnd["games"]:
                a = year_map[y].get(TEAM_NAME_ALIASES.get(g["team_a"], g["team_a"]))
                b = year_map[y].get(TEAM_NAME_ALIASES.get(g["team_b"], g["team_b"]))
                if not a or not b or a == b:
                    continue
                res = 0 if g["team_a_score"] > g["team_b_score"] else \
                      1 if g["team_a_score"] < g["team_b_score"] else 2
                add(po, a, b, res)
                add(po, b, a, 1 - res if res != 2 else 2)

    # 4) finalna struktura: klucz = owner_id każdej franczyzy z franchises.json
    by_owner = {f["owner_id"]: f for f in franchises}
    rivalries = {}
    for fr in franchises:
        oid = fr["owner_id"]
        opp_ids = sorted(set(reg.get(oid, {})) | set(po.get(oid, {})),
                         key=lambda o: (by_owner.get(o, {}).get("current_name", ""), o))
        opponents = []
        for opp in opp_ids:
            info = by_owner.get(opp, {})
            r = reg.get(oid, {}).get(opp, [0, 0, 0])
            p = po.get(oid, {}).get(opp, [0, 0, 0])
            opponents.append({
                "opponent_owner_id": opp,
                "opponent_name": info.get("current_name", opp),
                "opponent_previous_names": info.get("previous_names", []),
                "reg_wins": r[0], "reg_losses": r[1], "reg_ties": r[2],
                "po_wins": p[0], "po_losses": p[1], "po_ties": p[2],
            })
        rivalries[oid] = {"team_name": fr["current_name"], "opponents": opponents}
    return rivalries


def _wlt_win_rate(wins, losses, ties):
    """Win rate z bilansu W/L/T (remis = 0.5 wygranej; 0, gdy brak meczów)."""
    games = wins + losses + ties
    return (wins + 0.5 * ties) / games if games > 0 else 0.0


def _log_tie(label, tied_names, value):
    """Loguje remis (kilka identycznych wyników) – zwycięzcę wybrano dowolnie."""
    if len(tied_names) > 1:
        print(f"  [REMIS] {label}: {', '.join(tied_names)} (wartość: {value})")


def _franchise_owner_names(franchises):
    """Mapa owner_id -> owner_name z franczyz (fallback dla pustego owner_name)."""
    return {f["owner_id"]: f["owner_name"] for f in franchises}


def _flatten_matchups(all_matchups):
    """Spłaszcza matchups (rok -> tydzień -> mecze) do listy meczów z marginesem."""
    flat = []
    for year_str, weeks in all_matchups.items():
        for week_str, matches in weeks.items():
            for m in matches:
                flat.append({
                    "year": int(year_str),
                    "week": int(week_str),
                    "home_team": m["home_team"],
                    "home_score": m["home_score"],
                    "away_team": m["away_team"],
                    "away_score": m["away_score"],
                    "margin": round(abs(m["home_score"] - m["away_score"]), 2),
                })
    return flat


def _trivia_best_season_no_title(all_standings, franchises):
    """1. Najlepszy sezon bez tytułu: najwyższy win_rate wśród sezonów z final_standing != 1.

    final_standing == None traktujemy jak brak tytułu (spójnie z build_franchises),
    bo None != 1 – nie da się go pomylić z mistrzem.
    """
    owner_names = _franchise_owner_names(franchises)
    candidates = []
    for year_str, teams in all_standings.items():
        for team in teams:
            if team.get("final_standing") == 1:
                continue  # mistrz – pomijamy
            candidates.append({
                "year": int(year_str),
                "team_name": team["team_name"],  # nazwa z TEGO roku
                "owner_name": team.get("owner_name") or owner_names.get(team.get("owner_id")),
                "wins": team["wins"],
                "losses": team["losses"],
                "ties": team["ties"],
                "_rate": _wlt_win_rate(team["wins"], team["losses"], team["ties"]),
            })
    best = max(c["_rate"] for c in candidates)
    tied = [c for c in candidates if c["_rate"] == best]
    _log_tie("best_season_no_title",
             [f'{c["team_name"]} ({c["year"]})' for c in tied], round(best * 100, 1))
    c = tied[0]
    result = {
        "year": c["year"],
        "team_name": c["team_name"],
        "owner_name": c["owner_name"],
        "win_rate": round(c["_rate"] * 100, 1),  # procenty, 1 miejsce po przecinku
        "wins": c["wins"],
        "losses": c["losses"],
        "ties": c["ties"],
    }
    # "note" TYLKO przy remisie – UI pokazuje go jako <div class="tnote">
    if len(tied) > 1:
        others = [f'{t["team_name"]} ({t["year"]})' for t in tied[1:]]
        result["note"] = f"Remis z {', '.join(others)} – wybrano dowolnie"
    return result


def _trivia_worst_franchise_with_title(franchises):
    """2. Najsłabsza franczyza z tytułem: najniższy all-time win_rate przy championships > 0."""
    def _rate(f):
        return _wlt_win_rate(f["total_wins"], f["total_losses"], f["total_ties"])

    candidates = [f for f in franchises if f["championships"] > 0]
    worst = min(_rate(f) for f in candidates)
    tied = [f for f in candidates if _rate(f) == worst]
    _log_tie("worst_franchise_with_title", [f["current_name"] for f in tied], round(worst * 100, 1))
    f = tied[0]
    return {
        "owner_name": f["owner_name"],
        "current_name": f["current_name"],
        "win_rate": round(worst * 100, 1),
        "championships": f["championships"],
    }


def _trivia_best_franchise_no_title(franchises):
    """3. Najlepsza franczyza bez tytułu: najwyższy win_rate przy championships == 0 i min. 3 sezonach.

    Minimum 3 sezonów odrzuca przypadkowe jednosezonowe wyniki.
    """
    def _rate(f):
        return _wlt_win_rate(f["total_wins"], f["total_losses"], f["total_ties"])

    candidates = [f for f in franchises if f["championships"] == 0 and len(f["seasons"]) >= 3]
    best = max(_rate(f) for f in candidates)
    tied = [f for f in candidates if _rate(f) == best]
    _log_tie("best_franchise_no_title", [f["current_name"] for f in tied], round(best * 100, 1))
    f = tied[0]
    return {
        "owner_name": f["owner_name"],
        "current_name": f["current_name"],
        "win_rate": round(best * 100, 1),
        "championships": f["championships"],
    }


def _trivia_worst_champion_season(all_standings, franchises):
    """4. Najsłabszy sezon mistrzowski: najniższy win_rate wśród sezonów z final_standing == 1.

    Różni się od worst_franchise_with_title – tu liczy się JEDEN konkretny
    sezon, w którym drużyna zdobyła tytuł, nie cała historia franczyzy.
    """
    owner_names = _franchise_owner_names(franchises)
    candidates = []
    for year_str, teams in all_standings.items():
        for team in teams:
            if team.get("final_standing") != 1:
                continue  # nie mistrz tego roku – pomijamy
            candidates.append({
                "year": int(year_str),
                "team_name": team["team_name"],  # nazwa z TEGO roku
                "owner_name": team.get("owner_name") or owner_names.get(team.get("owner_id")),
                "wins": team["wins"],
                "losses": team["losses"],
                "ties": team["ties"],
                "_rate": _wlt_win_rate(team["wins"], team["losses"], team["ties"]),
            })
    worst = min(c["_rate"] for c in candidates)
    tied = [c for c in candidates if c["_rate"] == worst]
    _log_tie("worst_champion_season",
             [f'{c["team_name"]} ({c["year"]})' for c in tied], round(worst * 100, 1))
    c = tied[0]
    return {
        "year": c["year"],
        "team_name": c["team_name"],
        "owner_name": c["owner_name"],
        "win_rate": round(c["_rate"] * 100, 1),  # procenty, 1 miejsce po przecinku
        "wins": c["wins"],
        "losses": c["losses"],
        "ties": c["ties"],
    }


def _trivia_lowest_score_ever(all_matchups):
    """5. Najniższy pojedynczy wynik drużyny w dowolnym meczu (home_score i away_score osobno)."""
    candidates = []
    for year_str, weeks in all_matchups.items():
        for week_str, matches in weeks.items():
            for m in matches:
                # Sprawdzamy obie strony meczu jako osobne wpisy
                candidates.append({
                    "team_name": m["home_team"], "score": m["home_score"],
                    "year": int(year_str), "week": int(week_str),
                })
                candidates.append({
                    "team_name": m["away_team"], "score": m["away_score"],
                    "year": int(year_str), "week": int(week_str),
                })
    lowest = min(c["score"] for c in candidates)
    tied = [c for c in candidates if c["score"] == lowest]
    _log_tie("lowest_score_ever",
             [f'{c["team_name"]} ({c["year"]} W{c["week"]})' for c in tied], lowest)
    c = tied[0]
    return {
        "team_name": c["team_name"],
        "score": c["score"],
        "year": c["year"],
        "week": c["week"],
    }


def _trivia_closest_margin_ever(all_matchups):
    """6. Najciaśniejszy mecz BEZ remisu: najmniejsza NIEZEROWA różnica punktów.

    Mecze z różnicą równą 0 (prawdziwe remisy) pomijamy całkowicie – szukamy
    najmniejszej różnicy > 0. Remis w samej wartości różnicy (np. dwa mecze
    z różnicą 0.5) logujemy i wybieramy dowolny, jak w pozostałych polach.
    """
    flat = _flatten_matchups(all_matchups)
    no_draws = [m for m in flat if m["margin"] > 0]  # odrzuć prawdziwe remisy (0.0)
    closest = min(m["margin"] for m in no_draws)
    tied = [m for m in no_draws if m["margin"] == closest]
    _log_tie("closest_margin_ever",
             [f'{m["home_team"]} vs {m["away_team"]} ({m["year"]} W{m["week"]})' for m in tied],
             closest)
    m = tied[0]
    return {
        "year": m["year"],
        "week": m["week"],
        "team_a": m["home_team"],
        "team_a_score": m["home_score"],
        "team_b": m["away_team"],
        "team_b_score": m["away_score"],
        "margin": m["margin"],
    }


def _trivia_biggest_blowout_ever(all_matchups):
    """7. Największy pogrom: największa różnica |home_score - away_score| w meczu."""
    flat = _flatten_matchups(all_matchups)
    biggest = max(m["margin"] for m in flat)
    tied = [m for m in flat if m["margin"] == biggest]
    _log_tie("biggest_blowout_ever",
             [f'{m["home_team"]} vs {m["away_team"]} ({m["year"]} W{m["week"]})' for m in tied],
             biggest)
    m = tied[0]
    return {
        "year": m["year"],
        "week": m["week"],
        "team_a": m["home_team"],
        "team_a_score": m["home_score"],
        "team_b": m["away_team"],
        "team_b_score": m["away_score"],
        "margin": m["margin"],
    }


def _trivia_most_name_changes(franchises):
    """8. Franczyza z największą liczbą poprzednich nazw (previous_names)."""
    most = max(len(f["previous_names"]) for f in franchises)
    tied = [f for f in franchises if len(f["previous_names"]) == most]
    _log_tie("most_name_changes", [f["current_name"] for f in tied], most)
    f = tied[0]
    return {
        "owner_name": f["owner_name"],
        "current_name": f["current_name"],
        "previous_names": f["previous_names"],
        "count": len(f["previous_names"]),
    }


def _trivia_every_season_franchises(franchises, total_years):
    """9. Franczyzy obecne w KAŻDYM sezonie standings.json (seasons.length == liczba lat).

    Zwraca listę – takich franczyz może być więcej niż jedna.
    """
    result = [
        {
            "owner_name": f["owner_name"],
            "current_name": f["current_name"],
            "seasons_count": len(f["seasons"]),
        }
        for f in franchises
        if len(f["seasons"]) == total_years
    ]
    if not result:
        print("  [INFO] every_season_franchise: żadna franczyza nie grała we wszystkich sezonach")
    return result


def _trivia_biggest_comeback(franchises):
    """10. Największy comeback: najdłuższa przerwa między dwoma kolejnymi sezonami franczyzy.

    Np. sezony 2013-2018 i powrót 2023 -> przerwa 4 lata (2019-2022).
    """
    candidates = []
    for f in franchises:
        years = f["seasons"]
        for i in range(len(years) - 1):
            gap = years[i + 1] - years[i] - 1  # liczba lat pominiętych między sezonami
            if gap <= 0:
                continue  # sezony sąsiadujące – bez przerwy
            candidates.append({
                "owner_name": f["owner_name"],
                "current_name": f["current_name"],
                "gap_start": years[i] + 1,
                "gap_end": years[i + 1] - 1,
                "_gap": gap,
            })
    biggest = max(c["_gap"] for c in candidates)
    tied = [c for c in candidates if c["_gap"] == biggest]
    _log_tie("biggest_comeback",
             [f'{c["current_name"]} ({c["gap_start"]}-{c["gap_end"]})' for c in tied],
             biggest)
    c = tied[0]
    return {
        "owner_name": c["owner_name"],
        "current_name": c["current_name"],
        "gap_start": c["gap_start"],
        "gap_end": c["gap_end"],
        "gap_years": c["_gap"],
    }


def build_trivia(all_standings, franchises, all_matchups):
    """Buduje słownik 10 ciekawostek (data/trivia.json) z danych już w pamięci.

    Nie wykonuje ŻADNYCH nowych zapytań do ESPN – liczy wyłącznie z
    all_standings, franchises i all_matchups. Przy remisie wybiera pierwszego
    kandydata (kolejność lat) i loguje remis w konsoli.
    """
    total_years = len(all_standings)
    return {
        "best_season_no_title": _trivia_best_season_no_title(all_standings, franchises),
        "worst_franchise_with_title": _trivia_worst_franchise_with_title(franchises),
        "best_franchise_no_title": _trivia_best_franchise_no_title(franchises),
        "worst_champion_season": _trivia_worst_champion_season(all_standings, franchises),
        "lowest_score_ever": _trivia_lowest_score_ever(all_matchups),
        "closest_margin_ever": _trivia_closest_margin_ever(all_matchups),
        "biggest_blowout_ever": _trivia_biggest_blowout_ever(all_matchups),
        "most_name_changes": _trivia_most_name_changes(franchises),
        "every_season_franchise": _trivia_every_season_franchises(franchises, total_years),
        "biggest_comeback": _trivia_biggest_comeback(franchises),
    }


# ---------------------------------------------------------------------------
# PLAYOFFY – surowe API ESPN (requests, bez espn-api)
# ---------------------------------------------------------------------------
# Host lm-api-reads.fantasy.espn.com – fantasy.espn.com blokuje surowe zapytania
# (HTTP 202 + bot-challenge). To ten sam API v3, z którego korzysta espn-api
# (constant.py: FANTASY_BASE_ENDPOINT).
ESPN_API_BASE = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl"

# playoffTierType spoza tego zbioru oznacza mecz playoffowy (dowolny tier:
# WINNERS_BRACKET, WINNERS_CONSOLATION_LADDER, LOSERS_CONSOLATION_LADDER).
NON_PLAYOFF_TIERS = {None, "", "NONE"}

# Pola meczu, które MUSZĄ istnieć, żebyśmy uznali strukturę za znaną.
# Jakiegokolwiek brakuje -> nie zgadujemy, pomijamy cały rok.
# away/home są sprawdzane osobno w build_playoffs: mecz z JEDNĄ drużyną
# to znany wzorzec ESPN – wolny los (bye) – pomijamy sam mecz, nie rok.
REQUIRED_MATCH_FIELDS = ("id", "matchupPeriodId", "playoffTierType", "winner")
REQUIRED_TEAM_FIELDS = ("teamId", "pointsByScoringPeriod")


def _fetch_raw_schedule(year, swid=None, espn_s2=None):
    """Pobiera surową listę meczów ('schedule') z ESPN API dla danego roku.

    Lata <2018: endpoint leagueHistory – zwraca LISTĘ lig; bierzemy wpis
    z pasującym seasonId (gdy brak – ostatni). Lata 2018+: endpoint
    seasons/.../leagues – zwraca obiekt z kluczem 'schedule'.
    """
    cookies = {"SWID": swid, "espn_s2": espn_s2} if swid and espn_s2 else None
    if year < 2018:
        url = (f"{ESPN_API_BASE}/leagueHistory/{LEAGUE_ID}"
               f"?seasonId={year}&view=mMatchup&view=mMatchupScore")
        data = requests.get(url, cookies=cookies, timeout=60).json()
        if isinstance(data, list):
            data = next((e for e in data if e.get("seasonId") == year), data[-1])
    else:
        url = (f"{ESPN_API_BASE}/seasons/{year}/segments/0/leagues/{LEAGUE_ID}"
               f"?view=mMatchup&view=mMatchupScore")
        data = requests.get(url, cookies=cookies, timeout=60).json()
    return data.get("schedule", [])


def _get_undecided_team_pairs(year, week, swid=None, espn_s2=None):
    """Pobiera z surowego API listę par drużyn z meczami winner='UNDECIDED'.

    Wykorzystywane tylko na granicy trwającego sezonu, żeby wykryć mecze
    w trakcie rozgrywania (nie tylko te z zerami) i wykluczyć je pojedynczo.

    Zwraca set() z tuple (home_team_id, away_team_id) dla meczów z winner='UNDECIDED'.
    """
    cookies = {"SWID": swid, "espn_s2": espn_s2} if swid and espn_s2 else None

    # Używamy tylko view=mMatchup (bez mMatchupScore), bo potrzebujemy tylko pola 'winner'
    if year < 2018:
        url = (f"{ESPN_API_BASE}/leagueHistory/{LEAGUE_ID}"
               f"?seasonId={year}&view=mMatchup")
        data = requests.get(url, cookies=cookies, timeout=60).json()
        if isinstance(data, list):
            data = next((e for e in data if e.get("seasonId") == year), data[-1])
    else:
        url = (f"{ESPN_API_BASE}/seasons/{year}/segments/0/leagues/{LEAGUE_ID}"
               f"?view=mMatchup")
        data = requests.get(url, cookies=cookies, timeout=60).json()

    schedule = data.get("schedule", [])
    undecided = set()

    for match in schedule:
        # Sprawdzamy czy mecz dotyczy danego tygodnia (matchupPeriodId)
        if match.get("matchupPeriodId") != week:
            continue
        # Sprawdzamy czy winner to 'UNDECIDED'
        if match.get("winner") == "UNDECIDED":
            home = match.get("home", {})
            away = match.get("away", {})
            home_id = home.get("teamId")
            away_id = away.get("teamId")
            if home_id is not None and away_id is not None:
                undecided.add((home_id, away_id))

    return undecided


def build_playoffs(all_standings, swid=None, espn_s2=None):
    """Buduje drabinkę playoffów dla lat 2012–bieżącego roku ze surowego API ESPN.

    Dla każdego roku:
      - pobiera surowy 'schedule' (view=mMatchup&view=mMatchupScore),
      - wybiera mecze, gdzie playoffTierType nie jest puste/'NONE',
      - WALIDUJE strukturę: mecz musi mieć id/matchupPeriodId/
        playoffTierType/winner, a drużyny – teamId i pointsByScoringPeriod.
        Brak czegokolwiek = "nietypowa struktura, pomijam" (cały rok).
        Wyjątek: mecz z jedną drużyną (away/home == None) to wolny los
        (bye) – znany wzorzec ESPN, pomijamy tylko ten mecz.
      - mapuje teamId -> nazwę drużyny z JUŻ pobranych standings
        (bez dodatkowych zapytań do API),
      - sumuje pointsByScoringPeriod (obsługuje mecze 1- i wielotygodniowe),
      - grupuje mecze wg matchupPeriodId = runda.

    Zwraca (playoffs, ok_years, unusual_years):
      playoffs = {"2025": {"rounds": [{"matchup_period": 16, "games": [...]}]}, ...}
    """
    playoffs = {}
    ok_years = []
    unusual_years = []

    for year in PRIVATE_YEARS + PUBLIC_YEARS:
        year_str = str(year)
        # Drużyny z danego roku: team_id -> team_name (ze standings)
        team_names = {
            t["team_id"]: t["team_name"]
            for t in all_standings.get(year_str, [])
        }

        try:
            schedule = _fetch_raw_schedule(year, swid=swid, espn_s2=espn_s2)

            # Mecze playoffowe = tier spoza NON_PLAYOFF_TIERS
            playoff_matches = [
                m for m in schedule
                if m.get("playoffTierType") not in NON_PLAYOFF_TIERS
            ]

            # Walidacja struktury każdego meczu playoffowego – bez zgadywania.
            # Mecz z jedną drużyną (home lub away == None) to znany wzorzec
            # ESPN: wolny los (bye) w drabince – pomijamy TYLKO ten mecz.
            structure_ok = True
            bye_count = 0
            real_matches = []
            for m in playoff_matches:
                if any(m.get(f) is None for f in REQUIRED_MATCH_FIELDS):
                    structure_ok = False
                    break
                home, away = m.get("home"), m.get("away")
                if home is None and away is None:
                    structure_ok = False
                    break
                if home is None or away is None:
                    bye_count += 1
                    continue
                for team in (home, away):
                    if any(team.get(f) is None for f in REQUIRED_TEAM_FIELDS):
                        structure_ok = False
                        break
                    if team.get("teamId") not in team_names:
                        # Nie znamy nazwy drużyny – nie zapisujemy półdanych
                        structure_ok = False
                        break
                if not structure_ok:
                    break
                real_matches.append(m)

            if not structure_ok:
                raise ValueError("brak wymaganych pól w meczu playoffowym")

            # Mapowanie meczów na drabinkę
            rounds = {}
            for m in sorted(real_matches, key=lambda x: x.get("id") or 0):
                home = m["home"]
                away = m["away"]
                # Suma wszystkich kluczy pointsByScoringPeriod – działa dla
                # meczów 1-tygodniowych (1 klucz) i wielotygodniowych (2+ klucze)
                home_score = round(sum(home["pointsByScoringPeriod"].values()), 2)
                away_score = round(sum(away["pointsByScoringPeriod"].values()), 2)
                weeks = sorted(int(w) for w in home["pointsByScoringPeriod"])

                # winner: nazwa drużyny zamiast HOME/AWAY
                if m["winner"] == "HOME":
                    winner = team_names[home["teamId"]]
                elif m["winner"] == "AWAY":
                    winner = team_names[away["teamId"]]
                else:
                    winner = None  # np. UNDECIDED – nie zgadujemy

                game = {
                    "team_a": team_names[home["teamId"]],
                    "team_a_score": home_score,
                    "team_b": team_names[away["teamId"]],
                    "team_b_score": away_score,
                    "winner": winner,
                    "tier": m["playoffTierType"],
                    "weeks": weeks,
                }
                rounds.setdefault(m["matchupPeriodId"], []).append(game)

            playoffs[year_str] = {
                "rounds": [
                    {"matchup_period": period, "games": games}
                    for period, games in sorted(rounds.items())
                ]
            }
            ok_years.append(year)
            n_rounds = len(rounds)
            n_games = len(real_matches)
            bye_note = f", {bye_count} BYE pominięte" if bye_count else ""
            print(f"  [{year}] OK ({n_rounds} rund, {n_games} meczów{bye_note})")
        except Exception as e:
            unusual_years.append(year)
            print(f"  [{year}] nietypowa struktura, pomijam ({e})")

    return playoffs, ok_years, unusual_years


# ---------------------------------------------------------------------------
# GŁÓWNA LOGIKA SKRYPTU
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # 1. Wczytujemy dane logowania ze zmiennych środowiskowych (jeśli są)
    swid = os.environ.get("SWID")
    espn_s2 = os.environ.get("ESPN_S2")

    # Słownik, który będzie przechowywał wyniki: klucz = rok (str), wartość = lista drużyn
    all_standings = {}
    # Licznik sukcesów – żeby na końcu poinformować użytkownika
    success_count = 0
    total_years = len(PRIVATE_YEARS) + len(PUBLIC_YEARS)

    # 2. Pobieramy dane dla lat prywatnych (2012–2018) – z autoryzacją
    if not swid or not espn_s2:
        print("[!] SWID i/lub ESPN_S2 nie ustawione – pomijam lata prywatne.")
        print("    Uruchom: SWID=\"...\" ESPN_S2=\"...\" python fetch_league.py\n")
    else:
        print("--- LATA PRYWATNE (2012–2018) – z autoryzacją ---")
        for year in PRIVATE_YEARS:
            try:
                teams = fetch_year_standings(LEAGUE_ID, year, swid=swid, espn_s2=espn_s2)
                all_standings[str(year)] = teams
                print(f"  [{year}] OK ({len(teams)} drużyn)")
                success_count += 1
            except Exception as e:
                # Wypisujemy pełny błąd – chcemy wiedzieć, co poszło nie tak
                print(f"  [{year}] BŁĄD: {e}")

    # 3. Pobieramy dane dla lat publicznych (2019–bieżący rok) – bez autoryzacji
    print(f"\n--- LATA PUBLICZNE (2019–{PUBLIC_YEARS[-1]}) – bez autoryzacji ---")
    for year in PUBLIC_YEARS:
        try:
            teams = fetch_year_standings(LEAGUE_ID, year)
            all_standings[str(year)] = teams
            print(f"  [{year}] OK ({len(teams)} drużyn)")
            success_count += 1
        except Exception as e:
            print(f"  [{year}] BŁĄD: {e}")

    # 4. Pobieramy wyniki meczów tygodniowych – najpierw lata prywatne
    #    Słownik na wyniki meczów: rok -> tydzień -> lista meczów
    print("\n--- MECZE TYGODNIOWE (prywatne 2012–2018) ---")
    all_matchups = {}
    matchup_years_done = 0     # Licznik lat z powodzeniem

    if swid and espn_s2:
        for year in PRIVATE_YEARS:
            try:
                weeks = fetch_year_matchups(LEAGUE_ID, year, swid=swid, espn_s2=espn_s2)
                all_matchups[str(year)] = weeks
                # Liczymy drużyny z obiektu standings (już pobranego wcześniej)
                team_count = len(all_standings.get(str(year), []))
                week_count = len(weeks)
                print(f"  [{year}] OK ({week_count} tygodni, {team_count} drużyn)")
                matchup_years_done += 1
            except Exception as e:
                print(f"  [{year}] BŁĄD: {e}")
    else:
        print("[!] Pomijam – brak SWID/ESPN_S2.")

    # 5. Mecze tygodniowe dla lat publicznych (2019–bieżący rok)
    print(f"\n--- MECZE TYGODNIOWE (publiczne 2019–{PUBLIC_YEARS[-1]}) ---")
    for year in PUBLIC_YEARS:
        try:
            weeks = fetch_year_matchups(LEAGUE_ID, year)
            all_matchups[str(year)] = weeks
            team_count = len(all_standings.get(str(year), []))
            week_count = len(weeks)
            print(f"  [{year}] OK ({week_count} tygodni, {team_count} drużyn)")
            matchup_years_done += 1
        except Exception as e:
            print(f"  [{year}] BŁĄD: {e}")

    # 6. Pobieramy składy drużyn (rostery) – najpierw lata prywatne z auth
    print("\n--- ROSTERY (prywatne 2012–2018) ---")
    all_rosters = {}
    roster_years_done = 0
    roster_total_years = len(PRIVATE_YEARS) + len(PUBLIC_YEARS)

    # Dla lat prywatnych: każdy rok w osobnym try/except – błąd nie przerywa reszty
    if swid and espn_s2:
        for year in PRIVATE_YEARS:
            try:
                teams_rosters = fetch_year_rosters(LEAGUE_ID, year, swid=swid, espn_s2=espn_s2)
                # Liczymy drużyny i łączną liczbę zawodników we wszystkich rosterach
                team_count = len(teams_rosters)
                player_count = sum(len(t["players"]) for t in teams_rosters)
                all_rosters[str(year)] = teams_rosters
                if player_count == 0:
                    print(f"  [{year}] BRAK: brak zawodników w rosterach ({team_count} drużyn)")
                else:
                    print(f"  [{year}] OK ({team_count} drużyn, {player_count} zawodników razem)")
                    roster_years_done += 1
            except Exception as e:
                print(f"  [{year}] BRAK: {e}")
    else:
        print("[!] Pomijam – brak SWID/ESPN_S2.")

    # Rostery dla lat publicznych (2019–bieżący rok) – bez autoryzacji.
    # Dla roku bieżącego roster może być pusty (sezon jeszcze się nie zaczął
    # lub draft się nie odbył) – pobieramy go normalnie, obsługa pustych danych
    # dzieje się wewnątrz fetch_year_rosters.
    print(f"\n--- ROSTERY (publiczne 2019–{PUBLIC_YEARS[-1]}) ---")
    for year in PUBLIC_YEARS:
        try:
            teams_rosters = fetch_year_rosters(LEAGUE_ID, year)
            team_count = len(teams_rosters)
            player_count = sum(len(t["players"]) for t in teams_rosters)
            all_rosters[str(year)] = teams_rosters
            if player_count == 0:
                print(f"  [{year}] BRAK: brak zawodników w rosterach ({team_count} drużyn)")
            else:
                print(f"  [{year}] OK ({team_count} drużyn, {player_count} zawodników razem)")
                roster_years_done += 1
        except Exception as e:
            print(f"  [{year}] BRAK: {e}")

    # 7. Pobieramy dane z draftu – prywatne 2012–2018 z auth
    print("\n--- DRAFT (prywatne 2012–2018) ---")
    all_drafts = {}
    draft_years_done = 0
    draft_total_years = len(PRIVATE_YEARS) + len(PUBLIC_YEARS)

    if swid and espn_s2:
        for year in PRIVATE_YEARS:
            try:
                picks = fetch_year_draft(LEAGUE_ID, year, swid=swid, espn_s2=espn_s2)
                all_drafts[str(year)] = picks
                if not picks:
                    print(f"  [{year}] BRAK: brak danych draftu")
                else:
                    print(f"  [{year}] OK ({len(picks)} wyborów)")
                    draft_years_done += 1
            except Exception as e:
                print(f"  [{year}] BRAK: {e}")
    else:
        print("[!] Pomijam – brak SWID/ESPN_S2.")

    # Draft dla lat publicznych (2019–bieżący rok) – bez autoryzacji
    print(f"\n--- DRAFT (publiczne 2019–{PUBLIC_YEARS[-1]}) ---")
    for year in PUBLIC_YEARS:
        try:
            picks = fetch_year_draft(LEAGUE_ID, year)
            all_drafts[str(year)] = picks
            if not picks:
                print(f"  [{year}] BRAK: brak danych draftu")
            else:
                print(f"  [{year}] OK ({len(picks)} wyborów)")
                draft_years_done += 1
        except Exception as e:
            print(f"  [{year}] BRAK: {e}")

    # 8. Budujemy drabinkę playoffów – surowe API ESPN (requests), bo
    #    espn-api nie udostępnia playoffTierType. Wykorzystuje JUŻ pobrane
    #    standings do mapowania teamId -> nazwy drużyn.
    print(f"\n--- PLAYOFFY (2012–{PUBLIC_YEARS[-1]}) ---")
    all_playoffs, playoff_ok_years, playoff_unusual_years = build_playoffs(
        all_standings, swid=swid, espn_s2=espn_s2
    )
    print(f"Playoffy: {len(playoff_ok_years)}/{total_years} sezonów OK, "
          f"nietypowe: {playoff_unusual_years or 'brak'}")

    # 9. Łączymy świeżo pobrane dane z tym, co już jest na dysku.
    #    Bez SWID/ESPN_S2 lata 2012–2018 nie są pobierane – bez tego scalenia
    #    zostałyby nadpisane pustymi plikami. Dotyczy też lat, których pobranie
    #    nie udało się w tym przebiegu.
    output_dir = Path("data")
    output_dir.mkdir(exist_ok=True)

    def is_empty(value):
        if isinstance(value, dict):
            return not value or (set(value) == {"rounds"} and not value["rounds"])
        return not value

    for name, fresh in (
        ("standings", all_standings),
        ("matchups", all_matchups),
        ("rosters", all_rosters),
        ("draft", all_drafts),
        ("playoffs", all_playoffs),
    ):
        path = output_dir / f"{name}.json"
        saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        reused = [year for year, data in saved.items()
                  if year not in fresh or is_empty(fresh[year])]
        fresh.update({year: data for year, data in saved.items() if year in reused})
        if reused:
            print(f"[merge] {name}: zachowano z dysku {len(reused)} sezonów: "
                  f"{', '.join(sorted(reused))}")

    # Stabilna kolejność lat (2012, 2013, ...) niezależnie od tego, które
    # sezony pobrano w tym przebiegu – inaczej git pokazuje przepisanie
    # całych plików, choć zmienił się tylko bieżący sezon.
    def sort_years(data):
        return {year: data[year] for year in sorted(data, key=lambda y: int(y))}

    all_standings = sort_years(all_standings)
    all_matchups = sort_years(all_matchups)
    all_rosters = sort_years(all_rosters)
    all_drafts = sort_years(all_drafts)
    all_playoffs = sort_years(all_playoffs)

    # Zapis tabeli wyników (standings)
    standings_path = output_dir / "standings.json"
    with open(standings_path, "w", encoding="utf-8") as f:
        json.dump(all_standings, f, indent=2, ensure_ascii=False)

    # Zapis meczów tygodniowych (matchups)
    matchups_path = output_dir / "matchups.json"
    with open(matchups_path, "w", encoding="utf-8") as f:
        json.dump(all_matchups, f, indent=2, ensure_ascii=False)

    # Zapis składów drużyn (rosters)
    rosters_path = output_dir / "rosters.json"
    with open(rosters_path, "w", encoding="utf-8") as f:
        json.dump(all_rosters, f, indent=2, ensure_ascii=False)

    # Zapis wyników draftu
    draft_path = output_dir / "draft.json"
    with open(draft_path, "w", encoding="utf-8") as f:
        json.dump(all_drafts, f, indent=2, ensure_ascii=False)

    # Zapis historii franczyz (agregacja po stabilnym owner_id)
    franchises = build_franchises(all_standings)
    franchises_path = output_dir / "franchises.json"
    with open(franchises_path, "w", encoding="utf-8") as f:
        json.dump(franchises, f, indent=2, ensure_ascii=False)

    # Zapis rywalizacji H2H (bilans zasadniczy + playoffy per franczyza,
    # liczony WYŁĄCZNIE z danych już w pamięci – uogólnienie zweryfikowanej
    # logiki z diagnose_lublin_split.py na wszystkie franczyzy)
    rivalries = build_rivalries(all_standings, all_matchups, all_playoffs, franchises)
    rivalries_path = output_dir / "rivalries.json"
    with open(rivalries_path, "w", encoding="utf-8") as f:
        json.dump(rivalries, f, indent=2, ensure_ascii=False)

    # Zapis drabinki playoffów (build_playoffs)
    playoffs_path = output_dir / "playoffs.json"
    with open(playoffs_path, "w", encoding="utf-8") as f:
        json.dump(all_playoffs, f, indent=2, ensure_ascii=False)

    # Zapis ciekawostek (trivia) – liczone WYŁĄCZNIE z danych już w pamięci
    # (standings, franchises, matchups), bez nowych zapytań do ESPN.
    # Remisy kandydatów są logowane w konsoli jako [REMIS].
    print("\n--- CIEKAWOSTKI (trivia) ---")
    trivia = build_trivia(all_standings, franchises, all_matchups)
    trivia_path = output_dir / "trivia.json"
    with open(trivia_path, "w", encoding="utf-8") as f:
        json.dump(trivia, f, indent=2, ensure_ascii=False)

    # 9. Przebuduj bundle dla index.html – bez tego strona (zwłaszcza file://)
    #    czytałaby starą wersję danych i nie pokazywała bieżącego sezonu.
    bundle_path = build_bundle(output_dir)
    print(f"\nZapisano bundle:     {bundle_path}")

    # 10. Podsumowanie w konsoli
    print(f"\nZapisano standings:   {standings_path}")
    print(f"Zapisano matchups:    {matchups_path}")
    print(f"Zapisano rosters:     {rosters_path}")
    print(f"Zapisano draft:       {draft_path}")
    print(f"Zapisano franchises:  {franchises_path} ({len(franchises)} franczyz)")
    print(f"Zapisano rivalries:   {rivalries_path} ({len(rivalries)} franczyz)")
    print(f"Zapisano playoffs:    {playoffs_path} ({len(playoff_ok_years)} sezonów z drabinką)")
    print(f"Zapisano trivia:      {trivia_path}")
    print(f"Tabele: {success_count}/{total_years} sezonów  |  Mecze: {matchup_years_done}/{total_years} sezonów  |  Rostery: {roster_years_done}/{roster_total_years} sezonów  |  Draft: {draft_years_done}/{draft_total_years} sezonów  |  Playoffy: {len(playoff_ok_years)}/{total_years} sezonów")
