# Rohlík banner monitor (MVP)

Interní nástroj POS Media: 3× denně (ráno, poledne, večer) zjistí, které značky se zobrazují v RM display bannerech na Rohlik.cz, a zapíše to do CSV.

| Placement | Co se stahuje |
|---|---|
| `homepage` | Homepage banner |
| `search_btf` | Search Result BTF banner (na hledaném výrazu nezáleží) |
| `cart_review` | Cart review banner (stačí prázdný anonymní košík) |
| `recipe_detail` | Recipe detail banner (stejný pro všechny recepty) |

Každé načtení je nový anonymní uživatel (Praha, bez cookies). Prohlížeč není potřeba, jde o běžné HTTP požadavky. Skript načítá placement opakovaně, dokud přestanou přibývat nové bannery (HP 30 až 120 načtení, ostatní 15 až 80).

## Výstupy (`data/`)

| Soubor | 1 řádek = | Hlavní sloupce |
|---|---|---|
| `observations.csv` | banner × placement × běh | brand, advertiser_class, format, seen, slot1, samples, seen_rate, run_status |
| `runs.csv` | placement × běh | samples, unique_banners, house_share, status, saturated, errors |
| `banner_catalog.csv` | banner (číselník) | brand, třída, odkaz, produkty, kreativa (URL obrázku), first_seen, last_seen |

**advertiser_class:** `house` (privátní značky Rohlíku), `endemic` (banner vede na produkty prodávané na Rohlíku), `near-endemic` (jen ručně přes overrides), `non-endemic` (externí odkaz), `unknown` (microsite bez produktů, doplnit ručně).

Externí odkaz na doménu známé značky (např. `milka.cz`, když Milku už známe z produktů) se počítá jako `endemic`, ostatní externí domény jako `non-endemic`. Automaticky odvozené třídy u externích odkazů a microsite bez produktů ukazuje dashboard v tabulce **K ověření**. Opravu stačí zapsat do `config/overrides.csv`.

**status v runs.csv:**
- `ok`: normální běh
- `fallback`: 100 % house ads i po opakování za 2 minuty. Data z takového běhu nebrat jako „žádná konkurence“.
- `empty`: odpovědi bez bannerů (změna API/HTML?)
- `error`: požadavky selhaly (blokace IP?)

**seen_rate** = v kolika procentech načtení se banner objevil. Je to *observed* share, ne podíl na impresích.

## Konfigurace (`config/`)

- `house_brands.txt`: privátní značky Rohlíku, jedna na řádek. Novou privátní značku stačí připsat.
- `overrides.csv`: ruční přiřazení značky a třídy podle části odkazu (`pattern`). Použij ho pro:
  - microsites bez produktů (běh je vypíše v souhrnu jako „K ručnímu doplnění“)
  - hezčí název u externích webů (jinak se použije doména)
  - near-endemic inzerenty (oborové organizace a podobně)

Úprava overrides se propíše do `banner_catalog.csv` při dalším běhu.

## Zprovoznění na GitHubu (jednorázově, ~10 minut)

1. Na GitHubu vytvoř nový repozitář, doporučeně **Private** (privátní repo má zdarma 2 000 minut Actions měsíčně, jeden běh trvá typicky 4 až 6 minut, měsíčně tedy cca 400 až 600 minut, v nejhorším případě kolem 1 000).
2. Nahraj obsah této složky: **Add file → Upload files** a přetáhni všechny soubory a složky. Složka `.github` je na Macu skrytá: ve Finderu ji zobrazíš přes `Cmd + Shift + .`. Případně ji vytvoř ručně přes **Add file → Create new file** s cestou `.github/workflows/monitor.yml` a vlož obsah souboru.
3. **Settings → Actions → General → Workflow permissions**: zvol **Read and write permissions** (workflow ukládá data zpět do repa).
4. **Actions → Rohlik banner monitor → Run workflow**, zaškrtni **Rychlý test** a spusť. Rychlý test nic nezapisuje, jen ověří, že Rohlík z GitHubu odpovídá.
   - Zelený běh a v souhrnu tabulka značek: funguje.
   - Červený běh s `HTTP 403` / `Cloudflare`: Rohlík blokuje datacenter IP. MVP v této podobě z GitHubu nepojede, je potřeba jiné místo běhu.
5. Spusť jednou bez rychlého testu. Pak už běží samo 3× denně.

## Časy běhů

Workflow se spouští každou hodinu (GitHub plánované běhy zpožďuje i o 2 hodiny). Samotný sběr proběhne jednou v každém časovém okně (Praha): **ráno 7–11, poledne 12–16, večer 18–22**. Ostatní hodinové běhy se hned ukončí a nic nezapisují. Ruční spuštění s volbou **force** sbírá hned, i mimo okno.

Hodinové spouštění zajišťuje **cron-job.org** (volá GitHub API `workflow_dispatch`, každou hodinu v :17), protože GitHub vlastní plánované běhy často zahazuje. Vlastní `schedule` zůstává jako záloha; dvojí sběr nehrozí (běhy jdou za sebou a každé okno se sbírá jen jednou). Token pro cron-job.org je fine-grained, jen pro toto repo, oprávnění Actions: write, **platí do 30. 11. 2027**.

## Upozornění na výpadky

- Workflow skončí chybou (GitHub pošle e-mail), když selžou všechny placementy, nebo když **stejný placement** nevrací data (`error`/`empty`) **2 běhy po sobě**. Data se commitnou i tak.
- cron-job.org pošle e-mail po 3 neúspěšných voláních za sebou (např. vypršelý token), po zotavení a když job vypne.
- Dashboard ukazuje varování, když je poslední běh v datech starší než 20 hodin (noční mezera mezi sběry je kolem 13 h), a stav každého placementu z posledního běhu.
- Testy (`.github/workflows/tests.yml`) běží automaticky při každé změně kódu nebo konfigurace.

## Lokální spuštění

```bash
pip install -r requirements.txt
python monitor.py --quick --dry-run      # rychlý test, nic nezapisuje
python monitor.py                         # plný běh
python monitor.py --placements homepage   # jen jeden placement
python -m pytest tests                    # testy bez sítě
```

## Omezení

- Anonymní uživatel, Praha. Kampaně cílené na segmenty nebo jiné zóny mohou chybět (test 30. 11. 2026 rozdíl anonym/přihlášený neukázal).
- Z dat nepoznáme bid, budget ani cílení, jen kdo se zobrazuje, jak často, v jakém formátu a kam banner vede.
- Checkout banner v pokladně (vyžaduje přihlášení) není součástí MVP.
