# Planeswalker RSS v1.0

Free, unofficial category-specific Magic: The Gathering RSS generator. It uses
publisher article listings rather than Google News search. GitHub Actions runs
the collector every hour and GitHub Pages serves each XML feed to Readybot.
There is no bot token, webhook, API key, dedicated server, or paid RSS service.

## Quick start (GitHub CLI, recommended)

You need a free GitHub account, Git and GitHub CLI (`gh`) installed. Download and
extract this repository package. Open a terminal in the extracted
`planeswalker-rss` folder (the folder with `config.json`).

Authenticate locally using the normal GitHub CLI browser flow:

```powershell
gh auth login
git init -b main
git add .
git commit -m "Initial Planeswalker RSS release"
gh repo create planeswalker-rss --public --source=. --remote=origin --push
```

If Git requests your name/email, configure your own Git identity and retry the
commit. If a repository of that name already exists, choose a different name
rather than overwriting it.

Alternatively, create a **public** empty repository named `planeswalker-rss`
at https://github.com/new, and push this whole directory with Git or GitHub
Desktop. Be sure to include the hidden `.github/workflows/refresh.yml` file.
A private repo is not the intended free Pages setup. Do not upload credentials
or private article material; everything in this repo and its Pages site is public.

### Enable the RSS site

1. Open the new repository on GitHub.
2. Open **Settings → Pages**. Under Build and deployment, set **Source** to
   **GitHub Actions**. Do not select a branch as the publishing source.
3. Open **Actions → Refresh and publish RSS**.
4. Click **Run workflow**, select `main`, and run it. The initial push may have
   started a run before you enabled Pages; simply rerun after setup.
5. Open the run. Check the collection summary for every source. When the deploy
   job succeeds, open the environment's Pages URL or return to **Settings → Pages**.
6. The Pages home page displays one copyable RSS URL per enabled source, the
   latest detected article, and collection health.

The public Pages URL is normally
`https://YOUR-USERNAME.github.io/planeswalker-rss/` (replace both placeholders
if appropriate). Copy URLs from your exact deployed page; do not paste these
example URLs into Readybot as-is.

## Feed routes

| Source | Route relative to your GitHub Pages URL |
|---|---|
| TCGplayer Modern | feeds/tcgplayer-modern.xml |
| TCGplayer Commander | feeds/tcgplayer-commander.xml |
| TCGplayer Standard | feeds/tcgplayer-standard.xml |
| TCGplayer Pioneer | feeds/tcgplayer-pioneer.xml |
| TCGplayer Pauper | feeds/tcgplayer-pauper.xml |
| TCGplayer Legacy | feeds/tcgplayer-legacy.xml |
| TCGplayer Limited | feeds/tcgplayer-limited.xml |
| TCGplayer Premodern | feeds/tcgplayer-premodern.xml |
| MTGGoldfish (all articles) | feeds/mtggoldfish.xml |

In Readybot, add a feed subscription and choose the Discord destination channel.
For example, Modern → #modern-news. Repeat for the other formats. Readybot is
responsible for delivery and its own deduplication; this project just publishes
standard RSS 2.0 XML. No Discord setup is required in this project.

## What counts as a new article?

By default, the first successful scan records all current article IDs **without
publishing any of them**. On subsequent scans, only unseen, recent articles
with the matching game and format are added to the feed. Stable GUIDs use the
TCGplayer article ID (or canonical MTGGoldfish article URL); tracking parameters
are removed. Previously seen items are not reintroduced if they are reordered,
renamed, or edited on the website.

Because TCGplayer lists calendar dates rather than exact timestamps, dates are
represented as midnight UTC; the collector allows one day of timezone overlap
at initialization and a maximum 14-day discovery age. It cannot guarantee a
precise time of publication, or catch articles never shown in the first category
page during a scheduled check. Multi-format articles can appear in different
format feeds. No search-result pages, products or unrelated games are accepted.

The initial feed may be empty. This is intentional and avoids Discord backfill.
If Readybot refuses an empty feed, wait for a new article or, **before the first
successful scan**, change `initial_recent_count` to 1 in `config.json` to include
at most one genuinely recent listing (published within `initial_recent_days`,
default 7). This setting may publish one existing recent article per source.
Changing it after initialization does not reset existing feed history.

## Customize

Edit `config.json` in GitHub and commit it. Every supported category has its own
switch: set `enabled` to false for sources you do not want to monitor. Other options:

- `initial_recent_count`: 0–5 (default 0).
- `initial_recent_days`: 1–14 (default 7).
- `max_new_age_days`: 1–30 (default 14).
- `max_items`: 1–100 (default 50 per feed).

Article history is automatically stored on a separate `feed-state` branch.
Do not delete it or manually reset it unless you intend to rebaseline. The
workflow uses GitHub's automatic token only for that branch and Pages deployment.
A normal non-forced push preserves state across jobs; code is not altered.
If GitHub rejects the update, check repository Actions and branch rules.
If collection fails, the previous items remain available and the dashboard
reports the source error. An initial unsuccessful source publishes no posts.

The schedule is hourly at minute 17 UTC. The page is refreshed even if a source
fails, so inspect the source health and Actions summary rather than relying only
on the overall green workflow result. GitHub schedules may be delayed; public
repository schedules can be disabled after 60 days of inactivity and may need
manual re-enabling. Standard hosted runners and Pages are free for public
repositories under GitHub's usual limits. Nothing in the configuration uses
paid runners, proxies, or feed conversion services.

## Source policy and limitations

TCGplayer uses the site's visible article-card fields, including format, game,
article URL, headline and published date. The observed Modern category was
verified to contain 48 matching article cards on December 27, 2026. The other
category connectors share that structure but must be checked on the first
real GitHub run. MTGGoldfish uses its candidate native RSS endpoint
(`https://www.mtggoldfish.com/feed`), limited to dated article links. The native
endpoint's live response and Readybot integration have not been verified.

The collector respects robots.txt and the publisher's crawl delay (at least
10 seconds between same-host listing requests). It does not evade access
restrictions, solve CAPTCHAs, scrape article text, or use private APIs.
A publisher may change its layout or refuse GitHub's runner traffic. If that
happens, the feed stops adding items and reports the failure; it does not
substitute unrelated search results. Publisher thumbnails are linked, not
downloaded or rehosted. Site and article rights belong to their publishers.
This is an unofficial, unaffiliated community tool.

## Run locally (optional)

Python 3.12 is recommended.

```sh
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m unittest discover -s tests -v
python scripts/generate.py --base-url http://localhost:8000
python -m http.server 8000 --directory public
```

Use `http://localhost:8000` to inspect the generated dashboard. A local
`state.json` is ignored by Git. For a separate clean test, use a different
`--state` and `--output`. If your local Chromium is unavailable, you can skip
the browser fixture test with `SKIP_BROWSER_TEST=1`; the GitHub workflow does
not skip it. On GitHub, you need no local Python installation.

## Validation

The package includes tests for category/game and article-link filtering, stable
IDs, baseline behavior, rejection of stale newly encountered stories, optional
seed, RSS format and date, MTGGoldfish sample RSS/Atom parsing, dashboard escaping,
and a rendered-browser fixture matching the observed Modern markup. The fixture
entries are synthetic and never enter deployed feeds.
