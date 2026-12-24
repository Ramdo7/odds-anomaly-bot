# Bot de cuotas erróneas · LaLiga, Premier, Serie A, Bundesliga, Ligue 1 y Championship

Bot de Telegram que vigila Codere, Paf, Winamax y bwin, y a través de Oddschecker España también bet365, 888,
Betfair, William Hill, DAZN Bet y muchas más, en las 5 grandes ligas europeas y la Championship inglesa, y avisa de
dos tipos de oportunidad:

1. **Picks del modelo 🎯.** Para cada línea de "más de" que ofrecen las casas, el modelo calcula
   la probabilidad del suceso a partir del histórico de ESPN. Tiene en cuenta el ritmo del
   equipo o del jugador, el rival, si juega en casa o fuera y la forma reciente, y se recalibra
   cada día con sus propios resultados. Un pick sale si cumple las tres condiciones:
   * **racha** de 12/20 o mejor en sus últimos 20 partidos de su liga actual (un equipo recién
     ascendido o un jugador recién fichado de otra liga necesita 10/14 partidos en ella);
   * **cuota justa** del modelo de 2,00 o menos;
   * **EV** = mejor cuota × probabilidad − 1 de +10 % o más.
2. **Cuotas fuera de mercado ⚠️.** Una casa paga claramente más que las demás por lo mismo. La
   cuota justa es la que dan al menos otras 2 casas, quitándoles su margen.

Mercados: remates, remates a puerta, córners, tarjetas y faltas cometidas de cada equipo; remates, remates a puerta,
faltas cometidas y faltas recibidas de cada jugador (solo partidos de 60+ minutos).

Importe de cada apuesta según el EV: 10 € hasta +20 %, 15 € hasta +35 % y 20 € por encima
(`stakes:` en `config.yaml`).

**Reglas por liga:** las de `picks:` valen para todas; cada liga de `leagues:` puede cambiar las que
quiera con `rules:` (por ejemplo `rules: {min_hit_rate: 0.70, list_min_ev: 0.20}`).
`simular --comparar` dice qué reglas habrían ganado más en cada liga.

## Telegram

* **Aviso automático** con EV de +25 % o más, y solo si al menos 2 casas ofrecen esa línea. Lleva
  la cuota justa, la cuota de cada casa, cuánto apostar y un botón **💸 Apostado**.
* `/rachas`: todos los picks de los próximos 7 días, separados por día y partido, con la cuota justa,
  la cuota de cada casa y el importe. Los partidos de dentro de más de 48 h se leen cada 30 min (`far:`).
* `/balance`: ganancias y pérdidas de cada día en euros, en dos apartados: lo que tú apuestas
  (botón) y todo lo que recomienda el bot. Se actualiza solo unas horas después de cada partido.
* `/resumen` y mensaje automático a las 10:00: resultados de ayer en euros y picks de hoy.
* `/simular`: qué habría pasado en los partidos ya jugados con las cuotas que había.
* `/estado`: si el bot funciona y qué ha leído.
* Jugadores: ✅ titular cuando ESPN publica las alineaciones (~1 h antes). Si el jugador no es
  titular, el pick desaparece de `/rachas`, no se avisa y sale del balance de "todo lo recomendado"
  (si lo habías marcado como apostado, se queda en tu balance). Si ya te había llegado el aviso,
  te llega otro diciendo que no es titular.

## Puesta en marcha (servidor con Docker)

```bash
cp .env.example .env      # TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, BWIN_ACCESS_ID
docker compose build
docker compose run --rm oddsbot python -m oddsbot check       # ¿llega a ESPN y a cada casa?
docker compose run --rm oddsbot python -m oddsbot sync        # histórico de las 6 ligas (la 1.ª vez, ~10-15 minutos)
docker compose run --rm oddsbot python -m oddsbot calibrate   # recalibración inicial (unos 2 minutos)
docker compose run --rm oddsbot python -m oddsbot rachas      # ver los picks sin enviar nada
docker compose up -d                                          # arrancar 24/7
```

Otros comandos: `backtest` (el modelo frente a la racha pura en partidos pasados) y `balance`.

### Simular con partidos ya jugados

El bot guarda todas las cuotas que lee en `data/odds_archive.sqlite` (solo cuando cambian). Con
eso, `simular` repite los partidos ya jugados: toma las cuotas que había 3 horas antes de cada
partido, calcula los picks como lo haría el bot (racha y modelo solo con los partidos anteriores)
y los liquida con el resultado real, en euros.

```bash
docker compose run --rm oddsbot python -m oddsbot simular                 # cuotas de 3 h antes
docker compose run --rm oddsbot python -m oddsbot simular --momento cierre # última cuota antes del partido
docker compose run --rm oddsbot python -m oddsbot simular --comparar       # 12 combinaciones de reglas en cada liga
```
En Telegram, `/simular` da el resumen. Solo funciona con partidos jugados después de que el bot
empiece a guardar cuotas.
Después de cambiar `config.yaml`: `git pull` y `docker compose restart`.
Después de cambiar código: `git pull`, `docker compose build` y `docker compose up -d`.

## Archivos

| Archivo | Qué hace |
|---|---|
| `oddsbot/sources/` | Lectura de cada casa (Codere, Paf, Winamax, bwin) |
| `oddsbot/history.py` | Histórico de las 6 ligas desde la API pública de ESPN, en `data/history.sqlite` |
| `oddsbot/model.py` | Modelo: media de la liga × ataque del equipo × defensa del rival, casa/fuera |
| `oddsbot/calibration.py` | Recalibración diaria con el backtest |
| `oddsbot/streaks.py` | Picks del modelo, cuotas fuera de mercado e importes |
| `oddsbot/storage.py`, `tracking.py` | Seguimiento de cada pick, resultados y euros por día (`data/picks.sqlite`) |
| `oddsbot/notify.py` | Mensajes y botones de Telegram |
| `oddsbot/runner.py` | Un ciclo completo (cada 3 minutos) |

El mercado "Jugador - Total de faltas" de bwin cuenta las faltas cometidas (confirmado por su
soporte). No se usa el árbitro (ESPN no lo publica). Betfair, Luckia y 888sport se probaron y no se pueden leer de forma
estable desde un servidor.

## Tests

```bash
pip install -r requirements.txt pytest
pytest -q
```

## Oddschecker y casas donde apuestas

`oddschecker.com/es` junta las cuotas de casi todas las casas españolas. El bot lee de ahí los
mercados de remates, faltas, córners y tarjetas (como mucho cada `oddschecker.refresh_minutes`).

* `bet_at:` en `config.yaml` es la lista de casas donde tienes cuenta: solo ellas pueden dar la
  cuota de un pick. Las demás (Marca, Versus, LeoVegas, Betway…) solo sirven para la cuota de mercado.
* Las casas que comparten cuotas (Marca = Versus, 888 = William Hill, Paf = LeoVegas = YoSports = MonoPoly)
  cuentan una sola vez como "otras casas".
* Oddschecker tarda unos minutos en reflejar cambios: confirma la cuota en la casa antes de apostar.

## Cuota de cierre y casas caídas

* `/balance` muestra, en cada sección, la **cuota de cierre** (📉): de los picks cuyo partido ya empezó,
  qué porcentaje cerró con una cuota más baja que cuando salió, y cuánto mejor fue de media la tuya.
  Si la mayoría cierran más bajos, el bot encuentra valor antes que el mercado (fiable desde ~30-50 picks).
* Si una casa (o Oddschecker) lleva `health.hours` (3) horas sin dar cuotas mientras las demás sí dan,
  llega un aviso por Telegram explicando el motivo probable, y otro cuando vuelve. `/estado` también lo dice.

