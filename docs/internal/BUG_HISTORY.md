# SuburbDesk — historique des bugs (déplacé de CLAUDE.md, contenu inchangé)

## Bug Tracker — Statut HEAD

### 🔴 Sécurité (cross-tenant leaks)

**Sprint S0 clos au HEAD le 02/07/2026** — B1–B15 (scope/ACL backend) et
D7/D8 (BACKEND_DIRECT frontend) vérifiés route par route, plus S-1/S-2/S-3
mergés en prod (voir ✅ Fixés récemment). Aucune faille ouverte au HEAD.
Garder le pattern pour toute nouvelle route :
`resolve_request_scope()` ou `_require_admin()` en tête.

### 🟡 UX dégradée

Aucune ouverte au HEAD (07/07/2026). D10 et D17 étaient déjà fixés dans
les composants réécrits (AdminUsers.jsx `refresh()` après save ;
ListingsView.jsx alerte nommée par adresse) — entrées tracker périmées.

### 🟠 Performance

Aucune ouverte au HEAD (07/07/2026).
- P1 : mitigé — `_real_neighbours` est OSM-first avec cache
  (pipeline_api.py) ; le LIKE n'est plus qu'un fallback rare, borné
  LIMIT 1000, non indexable (wildcard initial).
- P2 : fixé — un seul fetch `/api/suburbs` au mount.
- P4 : fixé — pipeline auto-généré dans le cron nocturne (cab84d5).

### 🔵 Scraper / Data

Aucune ouverte au HEAD (07/07/2026). S1 ("20/20 new") fixé par
`normalize_reiwa_url` (source unique de vérité des URLs).

**Correction historique S2 (07/07/2026)** : le narratif du 02/07 était
faux. La branche par défaut du repo EST PlwVM (pas main) ; le vrai
workflow nightly est `.github/workflows/scrape_sales.yml` (16:00 UTC)
+ `scrape_rental.yml` (16:30 UTC), hébergés et exécutés sur PlwVM.
Les vraies causes des trous de données : Cloudflare (17-19/06), quota
Neon (24/06-01/07), solde IPRoyal (01-03/07).

### 💰 Conso proxy (fix 07/07/2026, commit 9f15b7b)

~430MB/nuit → ~0 (direct passe) ou ~130MB (nuit entière via proxy).
Trois mécanismes, tous dans scraper_utils.py :
1. Cache JS in-process (l'interception route désactivait le cache
   Chromium → 1.7MB re-téléchargés par page = 70% de la facture).
2. Direct-d'abord : proxy seulement après challenge Cloudflare détecté
   (`proxy_forced()` process-wide) ; verify_disappeared protégé contre
   les faux 'gone' en direct (retry batch complet via proxy).
3. Run du dimanche Perth supprimé (cron `* * 0-5`).
Vérif : logs GHA `proxy=on/off | asset cache {hits, mb_saved}`.

### ✅ Fixés récemment

| Fix | Commit |
|-----|--------|
| SENTINEL S1-S4 mergé en prod — events, signaux vendeurs, prediction ledger, morning brief + Today view (07/07/2026) | d85739c…7d82b11 |
| Conso proxy −70% min : cache JS + direct-d'abord + skip dimanche | 9f15b7b |
| Market Trends figés — snapshots désormais pris par le cron nocturne | b9569b0 |
| Badge sale-fallen cliquable — panneau adresse/date + GET /api/signals/sale-fallen | 8a73ad1 |
| Sprint S0 clos — B1-B15 + D7/D8 audités au HEAD, prod synchro (02/07/2026) | — |
| S-1 — admin takeover via login-by-email (grace path) | 4f78299 |
| S-2 — scope manquant sur /api/rentals/export | 53fc20a |
| S-3 — scope-gate POST /api/hot-vendors/uploads (legacy) | fa10667 |
| UX-1 — placeholders contact sur lettres clients | c532cc4 |
| D-3 — backfill sold_date destructif → one-shot (table schema_migrations) | aad303b |
| B-8 — faux succès magic-link sur cold start Render | 5b98ef4 |
| Set/Change password UI (contrepartie S-1) | 0b0246d, 2f8edec |
| Cron daily-scrape → exécute le code PlwVM au lieu de main archivé | main |
| Script filet de sécurité backup_sold_dates.py (avant migration D-3) | — |
| Sécurité — 11 routes scope-gated (B1-B15) | 572a192…8acb545 |
| Adresses strata/suffixe lettre OSM (2/80, 110A) | d98981c |
| Pipeline backfill route admin one-shot | 5066f38 |
| Pipeline auto-gen dans cron daily 5am | cab84d5 |
| Pipeline day filter (DD/MM/YYYY + ISO dual format) | 2076d62 |
| fetchScrapeStatus via BACKEND_DIRECT (D7) | 2fe9402 |
| Excel export 5min → 30s via lru_cache (A6/P3) | 28db44a |
| HotVendors spinner + cache mémoire switch report (A4) | 61d1d80 |
| Pipeline sold_date filtre strict + empty state | — |
| Report.jsx : Withdrawn en premier dans report-tables | 1149e75 |
| Multi-tenant profiles + suburb scoping | b39871c |
| Pipeline perf OSM prefetch async | 9208b4f |
| Keep-alive Render 14min | b6c9951 |
| Logo Acton lettre header green | 0327b83 |

---

