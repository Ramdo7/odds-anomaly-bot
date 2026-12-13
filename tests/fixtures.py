"""Small payloads that mirror the real responses captured on 13/12/2026
(Real Madrid - Osasuna), trimmed to the fields the parsers use."""

CODERE_EVENTS = [{
    "StartDate": "/Date(1797192000000)/", "isLive": False, "Locked": False,
    "StatisticsId": "72478780", "ParticipantHome": "Real Madrid", "ParticipantAway": "Osasuna",
    "Name": "Real Madrid - Osasuna", "NodeId": "14296647918",
}]

CODERE_GAMES = [
    {"Name": "2+ Faltas Recibidas", "Locked": False, "Results": [
        {"Name": "Aimar Oroz", "Odd": 2.0, "Locked": False},
        {"Name": "Kylian Mbappé", "Odd": 3.1, "Locked": False}]},
    {"Name": "1+ Tiros a Puerta con la Cabeza", "Locked": False, "Results": [
        {"Name": "Ante Budimir", "Odd": 7.0, "Locked": False}]},
    {"Name": "Tiros - Osasuna", "Locked": False, "Results": [
        {"Name": "9+", "Odd": 1.8, "Locked": False}, {"Name": "10+", "Odd": 2.1, "Locked": False},
        {"Name": "11+", "Odd": 2.55, "Locked": False}]},
    {"Name": "Total Córners Más/Menos Real Madrid", "Locked": False, "Results": [
        {"Name": "Más 8.5", "Odd": 2.05, "Locked": False},
        {"Name": "Menos 8.5", "Odd": 1.7, "Locked": False}]},
    {"Name": "Total Córner Más/Menos", "Locked": False, "Results": [
        {"Name": "Más 11.5", "Odd": 2.2, "Locked": False},
        {"Name": "Menos 11.5", "Odd": 1.6, "Locked": False}]},
]

PAF_LISTVIEW = {"events": [{"event": {
    "id": 1028209153, "homeName": "Real Madrid", "awayName": "Osasuna",
    "start": "2026-12-13T20:00:00Z", "state": "NOT_STARTED"}}]}

PAF_BETOFFERS = {"betOffers": [
    {"criterion": {"englishLabel": "Total Shots by Osasuna (Settled using Opta data)"},
     "outcomes": [
         {"type": "OT_OVER", "line": 9500, "odds": 2400, "status": "OPEN"},
         {"type": "OT_UNDER", "line": 9500, "odds": 1440, "status": "OPEN"},
         {"type": "OT_OVER", "line": 8500, "odds": 1920, "status": "OPEN"},
         {"type": "OT_UNDER", "line": 8500, "odds": 1680, "status": "OPEN"}]},
    {"criterion": {"englishLabel": "Player's shots (Settled using Opta data)"},
     "outcomes": [{"type": "OT_OVER", "line": 500, "odds": 1480, "status": "OPEN",
                   "participant": "Raul Moro"}]},
    {"criterion": {"englishLabel": "Total Corners"},
     "outcomes": [{"type": "OT_OVER", "line": 11500, "odds": 2180, "status": "OPEN"},
                  {"type": "OT_UNDER", "line": 11500, "odds": 1580, "status": "OPEN"}]},
    {"criterion": {"englishLabel": "Total Corners - 1st Half"},
     "outcomes": [{"type": "OT_OVER", "line": 4500, "odds": 1600, "status": "OPEN"}]},
]}

WINAMAX_STATE = {
    "matches": {"72478780": {"matchId": 72478780, "tournamentId": 36, "status": "PREMATCH",
                             "competitor1Name": "Real Madrid", "competitor2Name": "Osasuna",
                             "matchStart": 1797192000}},
    "bets": {
        "1": {"matchId": 72478780, "betTitle": "Recibe 1 o más faltas", "outcomes": [11], "available": True},
        "2": {"matchId": 72478780, "betTitle": "Recibe 2 o más faltas", "outcomes": [21], "available": True},
        "3": {"matchId": 72478780, "betTitle": "Recibe 3 o más faltas", "outcomes": [31], "available": True},
        "4": {"matchId": 72478780, "betTitle": "Recibe 4 o más faltas", "outcomes": [41], "available": True},
        "5": {"matchId": 72478780, "betTitle": "Recibe 5 o más faltas", "outcomes": [51], "available": True},
        "6": {"matchId": 72478780, "betTitle": "Recibe 6 o más faltas", "outcomes": [61], "available": True},
        "7": {"matchId": 72478780, "betTitle": "Número total córneres R. Madrid", "outcomes": [71, 72], "available": True},
        "8": {"matchId": 72478780, "betTitle": "Número de tiros por Osasuna", "outcomes": [81, 82], "available": True},
    },
    "outcomes": {
        "11": {"label": "Aimar Oroz ", "available": True}, "21": {"label": "Aimar Oroz ", "available": True},
        "31": {"label": "Aimar Oroz ", "available": True}, "41": {"label": "Aimar Oroz ", "available": True},
        "51": {"label": "Aimar Oroz ", "available": True}, "61": {"label": "Aimar Oroz ", "available": True},
        "71": {"label": "Más de 8,5", "available": True}, "72": {"label": "Menos de 8,5", "available": True},
        "81": {"label": "Más de 9,5", "available": True}, "82": {"label": "Menos de 9,5", "available": True},
    },
    "odds": {"11": 1.03, "21": 1.32, "31": 1.98, "41": 3.4, "51": 7.0, "61": 15.0,
             "71": 2.0, "72": 1.64, "81": 2.3, "82": 1.5},
}

BWIN_FIXTURES = {"fixtures": [{
    "id": "2:7922931", "stage": "PreMatch", "startDate": "2026-12-13T20:00:00.000Z",
    "addons": {"betRadar": 72478780},
    "participants": [
        {"name": {"value": "Real Madrid"}, "properties": {"type": "HomeTeam"}},
        {"name": {"value": "Osasuna"}, "properties": {"type": "AwayTeam"}},
        {"name": {"value": "Raúl Moro"}, "properties": {"type": "Player"}}]}]}

BWIN_FIXTURE_VIEW = {"fixture": {"optionMarkets": [
    {"name": {"value": "2 o más faltas"}, "status": "Visible", "options": [
        {"name": {"value": "Raúl Moro"}, "status": "Visible", "price": {"odds": 1.43}}]},
    {"name": {"value": "Osasuna: Tiros"}, "status": "Visible", "options": [
        {"name": {"value": "6+ tiros"}, "status": "Visible", "price": {"odds": 1.22}},
        {"name": {"value": "7+ tiros"}, "status": "Visible", "price": {"odds": 1.42}}]},
    {"name": {"value": "Real Madrid - Total de córners"}, "status": "Visible", "options": [
        {"name": {"value": "Más de 8,5"}, "status": "Visible", "price": {"odds": 1.95}},
        {"name": {"value": "Menos de 8,5"}, "status": "Visible", "price": {"odds": 1.75}}]},
    {"name": {"value": "2 o más entradas"}, "status": "Hidden", "options": []},
]}}
