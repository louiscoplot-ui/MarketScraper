# SuburbDesk — CLAUDE.md

Source de vérité unique du projet.

---

## Identité projet

**Produit** : SuburbDesk (SaaS B2B leads vendeurs Perth WA)
**Fondateur** : Louis Coplot. Il dirige le produit et ne code pas.
**Vision** : livrer chaque matin aux agences premium de Perth les leads vendeurs scorés
**Stade** : MVP live, validation demande en cours, 0 client payant
**Domaine** : suburbdesk.com

---

## Stack

| Couche | Tech | URL |
|--------|------|-----|
| Frontend | React 18 + Vite 5 | suburbdesk.com (Vercel) |
| Backend | Flask 3 + Python | marketscraper-backend.onrender.com (Render free) |
| DB | Postgres (Neon prod) / SQLite local | `USE_POSTGRES` flag |
| Scraper | Playwright + BeautifulSoup4 | Source : REIWA.com.au |
| Email | Resend HTTP API | `RESEND_API_KEY` env |
| Letters | python-docx | |
| Cron | GitHub Actions | sales `0 16 * * 0-5`, rentals `30 16 * * 0-5` UTC = minuit Perth lun–sam (dimanche Perth supprimé — conso proxy) |
| Proxy | IPRoyal résidentiel (facturé/GB) | direct-d'abord + cache JS depuis 07/07 — escalade auto si challenge Cloudflare |

**Repo** : github.com/louiscoplot-ui/MarketScraper
**Branche prod** : `claude/fix-scraper-missing-listings-PlwVM`

---

## Règle branches — Push sur PlwVM UNIQUEMENT

```bash
git push origin HEAD:claude/fix-scraper-missing-listings-PlwVM
```

**`main` est une branche orpheline archivée — ne jamais pusher dessus.**
Historiques divergents : `git merge-base HEAD origin/main` retourne vide.
Tout push sur `main` (normal ou `--force`) est interdit.

La branche courante de session (ex: `claude/fix-sprint-handoff-path-XXXX`) peut
être poussée en miroir si utile, mais PlwVM est la seule branche prod.

---

## Auth

- `access_key` : 32-char hex par user
- localStorage key : `agentdeck_access_key`
- HTTP header : `X-Access-Key`
- Interceptor global `main.jsx` — injecte header sur `/api/*`
- **`window.open()` et `<a href>` BYPASS l'interceptor** → tout download binaire = fetch+blob obligatoire
- Gate `before_request` dans `app.py` — exempt : `/api/auth/`, `/api/ping`
- `ADMIN_EMAIL` env → `role='admin'` automatique

---

## Vercel Timeout

**Hard limit : 25s.** Tout appel pouvant dépasser → utiliser BACKEND_DIRECT.

`BACKEND_DIRECT` est exporté par `frontend/src/lib/api.js`. Il vaut `''` sur les previews Vercel (CORS) : toujours importer la constante, jamais l'URL en dur.

Utilisé par : Pipeline, Hot Vendors, Market Report, PipelinePrint, Letters.

---

## Multi-tenant / Scoping

```python
resolve_request_scope()   # → (user, allowed_ids|None) — None = admin
_require_admin()          # → 403 si non-admin
user_can_access_suburb()
get_user_allowed_suburb_names()
```

**Toute nouvelle route doit checker le scope.** Faille critique si absent.

---

## Règles non-négociables

| Règle | Detail |
|-------|--------|
| `py_compile` | Obligatoire sur TOUT fichier backend `.py` modifié |
| `Vite build` | Obligatoire sur TOUT fichier frontend modifié |
| Accord avant prod | Travailler librement sur une branche. Avant tout push sur PlwVM, migration, suppression ou modif Render/Vercel/GitHub Actions : montrer le diff, la raison, le risque, comment vérifier, comment revenir en arrière, puis attendre le oui de Louis |
| Un sujet par commit | Plusieurs fixes peuvent partir dans un même push validé, un commit chacun |
| Expliquer | Après chaque changement : fichiers touchés, circulation des données, comment tester, ce qui pourrait casser, un concept à retenir. Puis demander à Louis de reformuler |
| Pas de refactor | Zéro amélioration non demandée |
| No new deps | Pas de nouvelle dépendance sans demande |
| fetch+blob | Jamais window.open pour downloads binaires |
| Migrations | Idempotentes, dans db_schema.py, wrappées try/except. One-shot destructif : gaté par `_migration_done` / `_mark_migration` |
| Scope check | resolve_request_scope() ou _require_admin() sur toute route |
| Cite file:line | Pour chaque claim dans les audits |

---

## Format commit

```
fix(scope): one-line summary, 72 chars max

- Why this change (not what the diff already shows)
- Edge case covered, if any
- Expected impact
```

Préfixes : `fix:` `feat:` `perf:` `ux:` `sec:` `chore:`
Messages et noms de branches en anglais. Identité Git normale de Louis, pas de "Co-Authored-By" ni "Generated with Claude".
Ne jamais réécrire l'historique.

---

## Agents disponibles dans `.claude/`

| Agent | Quand l'utiliser |
|-------|-----------------|
| `suburbdesk-bugfixer` | Bug reporté — screenshot, erreur console, UI cassée |
| `suburbdesk-feature` | Nouvelle feature décrite en langage naturel |
| `suburbdesk-shipper` | Changements prêts → commit + push sur PlwVM après accord |

---

## État et historique

Aucun bug ouvert connu au 07/07/2026. L'historique complet (sécurité S0, proxy, fixes et SHA) est dans
`docs/internal/BUG_HISTORY.md` : le lire avant de toucher au scraper, au proxy ou au scoping.

À retenir :
- Le nightly est `scrape_sales.yml` (16:00 UTC) + `scrape_rental.yml` (16:30 UTC), sur PlwVM. Perth n'a pas d'heure d'été.
- Scraper : connexion directe d'abord, proxy seulement après un challenge Cloudflare (`proxy_forced()`).
- Les URLs REIWA passent toutes par `normalize_reiwa_url`.
- Ne jamais réduire les délais entre requêtes REIWA ni en ajouter à un flux existant.

---

## Pricing SaaS (validé, pas encore implémenté)

- Starter $99/mo : 1 suburb, 1 user, scrape 5am
- Pro $199/mo : 5 suburbs, 2 users, scrape 2x/jour, email digest
- Agency $349/mo : suburbs illimités, multi-user, white-label

---

## Patterns fréquents — copier/coller

### Download binaire authentifié
```js
const res = await fetch(`${BACKEND_DIRECT}/api/route`, {
  headers: { 'X-Access-Key': localStorage.getItem('agentdeck_access_key') }
})
const blob = await res.blob()
const url = URL.createObjectURL(blob)
const a = document.createElement('a'); a.href = url; a.download = 'file.xlsx'; a.click()
URL.revokeObjectURL(url)
```

### Route backend scopée
```python
@app.route('/api/resource', methods=['GET'])
def get_resource():
    user, allowed_ids = resolve_request_scope()
    # allowed_ids = None → admin, pas de filtre
    # allowed_ids = [1,2,3] → filtrer par suburb_id IN allowed_ids
```

### Migration idempotente
```python
# db_schema.py
try:
    _Cur.execute("ALTER TABLE listings ADD COLUMN new_col TEXT")
except Exception:
    pass  # déjà existe
```

---

