# AI-handelsbot voor Bybit: BTC, ETH, SOL, XRP

Een AI-model bekijkt elke 4 uur de markt en handelt in BTC, ETH, SOL en XRP.
Ingesteld: **paper** (echte koersen, nepgeld), 2.000 USDT, Bybit USDT-perpetuals met **10x hefboom**, long en short.

> Handelen in crypto kan je je inleg kosten. Er is geen bewijs dat deze bot winst maakt.

## Starten

Vereist: Python 3.10+ en Claude Code met een Claude-abonnement, of een OpenAI-API-key. Zie [AI-model](#ai-model).

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # vul zo nodig je gegevens in

python -m bybit_bot check        # test de verbinding met Bybit
python -m bybit_bot once         # één beslisronde
python -m bybit_bot run          # doorlopend, stoppen met Ctrl+C
python -m bybit_bot status       # waarde en posities
```

Draai de bot op een computer of server in een regio waar Bybit beschikbaar is.

## Modi (`mode` in `config.json`)

| Mode | Koersen | Orders | Nodig |
|---|---|---|---|
| `paper` | echt | gesimuleerd, 0,1% kosten | alleen het AI-model |
| `demo` | echt | naar Bybit Demo Trading, nepgeld | API-key gemaakt binnen Demo Trading |
| `live` | echt | **echt geld** | gewone API-key en `LIVE_TRADING_BEVESTIGD=ja` in `.env` |

Volg de volgorde paper, demo, live. Geef de API-key alleen rechten voor spot-handel, **nooit voor opnames**,
en beperk hem tot je eigen IP-adres. Demo en live vereisen een Unified Trading Account.

## AI-model

| `ai_provider` | `model` | Nodig |
|---|---|---|
| `claude` (standaard) | `opus` (ingesteld), `sonnet` of `haiku` | Claude Code en een Claude-abonnement |
| `openai` | bijvoorbeeld `gpt-4o` | `OPENAI_API_KEY` in `.env` |

Voor `claude`: installeer [Claude Code](https://code.claude.com/docs/en/setup), start één keer `claude` en log in.
Op een server zonder browser gebruik je het token van `claude setup-token` als `CLAUDE_CODE_OAUTH_TOKEN`.
Claude krijgt geen tools en ziet je Bybit-keys niet; het doet voorstellen die de bot tegen de limieten houdt.

De beslissingen tellen mee in de limieten van je abonnement. Is de limiet op, dan slaat de bot beslissingen over;
de stop-loss werkt door. De [voorwaarden](https://code.claude.com/docs/en/legal-and-compliance) gaan uit van gewoon
persoonlijk gebruik en noemen een automatische bot niet. Voor echt geld is een API-key de betere keuze.

## Regio, munt en hefboom

- `region`: `"global"` gebruikt bybit.com, `"eu"` gebruikt bybit.eu, `"kraken"` geeft Kraken-koersen (alleen paper).
  Lukt de verbinding met bybit.com niet, gebruik dan voor paper `"kraken"`.
- `leverage: 1` is spot. Hoger betekent USDT-perpetuals: `quote` moet `"USDT"` zijn en `region` `"global"` of `"kraken"`.
- **Hefboom werkt alleen in paper.** Echte hefboomorders zijn niet ingebouwd; `demo` en `live` weigeren te starten.
- Bybit beperkt zijn wereldwijde platform voor inwoners van de EER, waaronder Nederland. Voor echt geld is daar
  Bybit EU bedoeld: `region: "eu"`, `quote: "USDC"`, `leverage: 1`.
- Met hefboom kan de bot ook **short** gaan: winst bij een daling, verlies bij een stijging. Per munt is er één
  richting tegelijk. Alle limieten gelden voor long en short samen, zonder ze tegen elkaar weg te strepen.
- De simulatie rekent 0,055% kosten per order, 0,01% financiering per 8 uur (alleen longs) en liquidatie bij ongeveer
  9,5% koersbeweging tegen je positie in (10x). Werkelijke tarieven en slippage wijken af. De koers wordt alleen op controlemomenten bekeken.

## Risicolimieten

Percentages gaan over de **positiewaarde**, niet over de marge. Hefboom verlaagt dus de benodigde marge, maar
vergroot de positie niet vanzelf.

De limieten staan onder `risk` in `config.json` en worden in code afgedwongen. Het AI-model kan ze niet omzeilen.

| Instelling | Standaard | Betekenis |
|---|---|---|
| `max_order_pct` | 10 | grootste aankoop, % van de portefeuille |
| `max_position_pct` | 25 | maximaal in één munt; met 8% stop-loss is dat ongeveer 2% verlies van de portefeuille |
| `max_total_exposure_pct` | 60 | maximaal in alle munten samen |
| `stop_loss_pct` | 8 | **harde bovengrens** voor het verlies ten opzichte van de gemiddelde instapprijs; het AI-model mag krapper |
| `take_profit_pct` | 16 | standaard take-profit als het AI-model geen eigen plan opgeeft |
| `max_daily_loss_pct` | 5 | geen aankopen meer tot de volgende dag (UTC) |
| `max_drawdown_pct` | 20 | geen aankopen meer onder dit totale verlies |
| `max_trades_per_cycle` | 4 | maximaal aantal AI-transacties per ronde |

Binnen deze grenzen beslist het AI-model zelf over openen, verkleinen en sluiten. Per positie legt het een exitplan
vast dat de bot tussen de beslisrondes uitvoert:

- een eigen stop-loss, hooguit `stop_loss_pct`;
- maximaal 3 take-profits in stappen, elk voor een deel van de dan resterende positie;
- een trailing stop, die meeschuift met de beste koers en nooit terug.

`budget` is het bedrag waarmee de bot mag werken. Munten die je zelf al had, laat hij met rust.

## Goed om te weten

- **Stop-loss en take-profit werken alleen zolang de bot draait.** Ze staan niet als order bij Bybit. Stop je de bot,
  dan blijven posities open en onbewaakt. Bij snelle dalingen kan de verkoopprijs lager liggen.
- De boekhouding staat in `state/`. Verwijder die niet zolang er posities open zijn: dan vergeet de bot ze.
  Een ander `budget` geldt pas bij een nieuwe boekhouding.
- Handel niet zelf in munten die de bot heeft gekocht; dan klopt zijn boekhouding niet meer.
- Elke beslisronde verbruikt AI-tegoed of abonnementslimiet. Pas zo nodig `decision_interval_minutes` aan.

## Dashboard

Adres: <https://alicetin1905-ux.github.io/Ai-Bot/>. Koersen komen in je browser rechtstreeks van Bybit; de bot
publiceert zijn status ongeveer elke 2 minuten naar de branch `dashboard-data`.

**Als app installeren:** iPhone/iPad: open het adres in Safari > Deel > *Zet op beginscherm*. Mac: Safari > Archief >
*Voeg toe aan Dock*. Chrome of Edge: installatie-icoon in de adresbalk.

1. **Pages aanzetten (eenmalig):** repository > Settings > Pages > *Deploy from a branch* >
   branch `claude/charming-volta-ewhqff`, map `/docs` > Save.
2. **Token maken:** GitHub > Settings > Developer settings > Fine-grained tokens. Kies alleen deze repository en
   alleen *Contents: Read and write*. Zet het token in `.env` bij `DASHBOARD_GITHUB_TOKEN`.
3. Start de bot opnieuw.

**Het dashboard is openbaar.** In paper en demo zijn bedragen, transacties en AI-uitleg voor iedereen zichtbaar.
In live-modus worden bedragen percentages van je startbudget en blijft de AI-uitleg weg, tenzij je
`DASHBOARD_LIVE_BEDRAGEN=ja` zet. Munten, tijdstippen en aankoopprijzen blijven wel zichtbaar.
Zonder token publiceert de bot niets. Je API-keys worden nooit gepubliceerd.

## Tijdelijk op GitHub draaien (paper)

De workflow `.github/workflows/paper-bot.yml` draait de bot met nepgeld, steeds bijna 6 uur achter elkaar; de
planning van GitHub start daarna de volgende. Koersen komen van Kraken, omdat Bybit de regio van GitHub-servers
blokkeert. Nodig: het secret `CLAUDE_CODE_OAUTH_TOKEN` (Settings > Secrets and variables > Actions) met het token uit
`claude setup-token`. Zonder token publiceert de bot alleen zijn status en opent hij geen posities.

De workflow stopt vanzelf op de datum bij `STOP_NA`. Zet hem uit (Actions > Paper-bot > Disable workflow) voordat
je de bot met dashboard op je eigen computer start, anders overschrijven ze elkaars status.

## Verschil met HKUDS/AI-Trader

De crypto-agent van [AI-Trader](https://github.com/HKUDS/AI-Trader) simuleert op historische bestanden;
de Bybit-module daar is niet aan de agent gekoppeld. Deze repository neemt het agent-concept en delen van de
prompt over (MIT, zie `NOTICE`) en voegt live koersen, echte orderverwerking en risicolimieten toe.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```
