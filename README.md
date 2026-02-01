## Start med at sørge for at alle requ. er installeret:
`pp install -r requirements.txt`

---

## Brug en dev. version af chrome for noge af scripts virker:
**Trin 1: Luk alle Chrome-vinduer**
Luk Chrome helt (også i tray), så profilen ikke er låst.

**Trin 2: Start Chrome med Remote Debugging**
Åbn PowerShell og kør:
`$chrome="C:\Program Files\Google\Chrome\Application\chrome.exe"`
`& $chrome --remote-debugging-port=9222 --user-data-dir=".\chrome-profile"`
Det åbner en ny Chrome med en separat profil-map (“chrome-profile”), så det ikke roder med din normale.

**Trin 3: Etabler session i browseren**
I den Chrome der åbner:
Gå til [cvr.dk](https://datacvr.virk.dk/)
Find en vilkår/consent/challenge og gennemfør den (hvis den dukker op)
Åbn ét af dine download-links manuelt (en af downloadDokumentForVirksomhed?...) og bekræft at den faktisk downloader/viser offentliggorelse.xml uden 403.
Når det virker manuelt i den Chrome, er clearance/cookies etableret.

**Trin 4: Kør scriptet i “CDP mode”**
Nu kan scriptet “hooke” på den kørende Chrome og downloade gennem samme session.

--- 

## Udvælg et X antal tilfældige rækker fra Excel fil.
`python sample_virksomheder.py -i [inputfile.xlsx] -o [outputfil].xlsx -n XXX -s YYY`

**XXX=** antal linier der i output.
**YYY=** Random State (giv et tal for reproducerbarhed) - hvis tom, kan man ikke reroducere.

--- 
## Find Xbrl Links og udtræk facts.
Tager en csv fil med cvr numre og navne, og henter XBRL Filer fo 5 år, udtrækker alle "Facts", og gemmer det i flere brugbare csv filer.

`python cvr_find_and_extract_xbrl.py --input data\Virksomheder.csv --outdir out\virk`

---
## Udtræk oplysninger til fælles "Statement" fil IKKE FÆRDIG
Tager "long"-versionerne af csv udtrækket ovenover (konkurs og ikke konkurs) og laver en "Statement.csv" fil samler de to lister, og kun har de relevante regnkabstal

```
python cvr_buid_statement_dataset.py ^
  --long_konkurs "fil_med_listen_over_konkurser_og_xbrl_filer_long.csv" ^
  --long_ikke_konkurs "fil_med_long.csv" ^
  --outdir "out\dataset" ^
  --out_sep "," ^
  --write_debug_missing
```

---
