# API Performance PRD (Backend)

## Overview

A review of the FastAPI backend found several endpoints that do far more database and disk work than they need to. The worst cases sit on the two paths that grow with usage: the **redirect path** (every click on a short link) and the **analytics endpoint** (every dashboard chart). Neither causes problems at today's traffic, but both grow linearly with clicks, and the analytics timeseries in particular will fail outright on a busy project with `interval=all`.

This PRD lists each problem, the fix, and how to know it worked. It also covers a missing ownership check that was found during the same review. That check is a security fix, not an optimization, and it ships first.

No API response shapes change, except that analytics breakdowns gain a row limit (see [Breakdown row limits](#5-breakdown-row-limits)).

---

## Goals

1. Each click on a short link costs at most 3 database queries, and does no per-click file opening.
2. The analytics timeseries query returns one row per bucket, not one row per click.
3. Every authenticated project endpoint checks access in a single query.
4. No analytics breakdown returns an unbounded number of rows.
5. A project member can only edit or delete links in their own project.

## Non-goals

- Caching (Redis or in-process) for link lookups or subscriptions.
- A click rollup table. The [analytics PRD](analytics-prd.md#future-rollup-compatibility) already plans for one behind the existing CRUD functions; this work does not need it.
- Changes to rate limits.

---

## Already done

These came out of the same review and are already in the working tree.

| Change | Where | Effect |
| --- | --- | --- |
| `get_project_links` loads tags with `selectinload` and counts clicks with a correlated subquery | [`be/crud/link.py`](../../../be/crud/link.py) | The link list went from 1 + N queries to 2, and clicks are only counted for the links on the current page |
| Index `ix_link_project_created` on `link(project_id, created_at)` | [`be/models/link.py`](../../../be/models/link.py), migration `51b0d418d0cc` | Covers the project filter and the newest-first sort used by the link list and analytics |

---

## Work items

Ordered by priority. P0 ships first and on its own.

### 1. Link ownership check on update and delete (P0, security)

**Problem.** `PATCH` and `DELETE /projects/{project_slug}/links/{link_id}` check that the caller is a member of `project_slug`. They then call [`update_link`](../../../be/crud/link.py) and [`delete_link`](../../../be/crud/link.py), which load the link by `link_id` alone. A member of any project can edit or delete a link in any other project if they know its UUID.

**Fix.** Pass `project_id` into both CRUD functions and load the link with `Link.id == link_id AND Link.project_id == project_id`. A link in another project returns `404 Link not found`, the same response as a link that does not exist, so the endpoint does not reveal which UUIDs are valid.

**Acceptance.**
- A member of project A gets `404` when they `PATCH` or `DELETE` a link that belongs to project B, and the link is unchanged.
- Updating and deleting a link in your own project still works.

### 2. Timeseries aggregation in the database (P1)

**Problem.** [`get_timeseries_raw`](../../../be/crud/analytics.py) selects the `created_at` of every matching click, and [`_bucket_timeseries`](../../../be/services/analytics_service.py) counts them in a Python loop. Memory use and response time grow with the number of clicks in the window. With `interval=all`, that is every click the project has ever had.

**Fix.** Group by the truncated timestamp in SQL and return `(bucket, count)` rows.

| Dialect | Hour bucket | Day bucket |
| --- | --- | --- |
| PostgreSQL | `date_trunc('hour', created_at)` | `date_trunc('day', created_at)` |
| SQLite (dev) | `strftime('%Y-%m-%d %H:00:00', created_at)` | `strftime('%Y-%m-%d 00:00:00', created_at)` |

Choose the expression from `db.bind.dialect.name`, the same way [`crud/billing.py`](../../../be/crud/billing.py) picks its insert function. SQLite returns strings, so parse them to `datetime` in the CRUD function. Keep `_generate_buckets` in the service so empty hours and days still appear with `clicks: 0`.

**Acceptance.**
- The response for every `interval` and filter combination is identical to the current implementation.
- The query returns at most one row per bucket: 24 rows for `24h`, and at most 90 rows for `90d`.
- Works on both PostgreSQL and SQLite.

### 3. Reuse one GeoIP reader (P1)

**Problem.** [`_resolve_geo`](../../../be/services/link_service.py) opens a new `geoip2.database.Reader` for every click, which opens and maps the GeoLite2 database file each time.

**Fix.** Open the reader once, on first use, and keep it at module level. `geoip2`'s reader is safe to share across the executor threads `record_click` already uses. If the file is missing or fails to open, return the existing `"unknown"` values and try again on the next click, so a missing file does not take down redirects.

**Acceptance.**
- The database file is opened once per process, not once per click.
- Clicks still record the correct country, city and country code.
- With `GEOIP_DB_PATH` pointing at a missing file, redirects still work and clicks record `"unknown"`.

### 4. Fewer queries per click (P1)

**Problem.** Recording one click on a project link runs 5 queries:

| # | Query | Source |
| - | --- | --- |
| 1 | Select the project subscription | `get_plan` in [`entitlements.py`](../../../be/services/entitlements.py) |
| 2 | `INSERT … ON CONFLICT DO NOTHING` on the usage row | `ensure_usage_row` in [`crud/billing.py`](../../../be/crud/billing.py) |
| 3 | `UPDATE` the usage counter if below the limit | `increment_usage_if_below` |
| 4 | Insert the click and commit | `create_click` in [`crud/click.py`](../../../be/crud/click.py) |
| 5 | `SELECT` to refresh the click | `create_click` |

The usage row exists for every click after the first in a period, so query 2 almost always does nothing. Nothing reads the refreshed click, so query 5 is wasted.

**Fix.**
- In `_consume`, run the `UPDATE` first. Only when it matches no row (the row is missing, or the limit is reached), run the `ON CONFLICT DO NOTHING` insert and the `UPDATE` again. A click over the limit costs 4 queries, but that path is rare.
- Remove `db.refresh(click)` from `create_click`, and stop returning the click if no caller uses it.

`reserve_link` uses the same `_consume`, so creating a link gets the same saving.

**Acceptance.**
- A click on a project link within quota runs 3 queries: subscription, update, click insert.
- The first click of a new period still creates the usage row and counts.
- Clicks over the quota are still dropped, and links over the quota still return `402`.
- Two simultaneous first clicks of a period do not lose a count or raise an error. The `ON CONFLICT DO NOTHING` insert already handles this race and must stay.

### 5. Breakdown row limits (P2)

**Problem.** Every breakdown in [`crud/analytics.py`](../../../be/crud/analytics.py) except `top_links` returns every distinct value in the window. Referrer hosts and cities can run into the thousands.

**Fix.** Add an optional `limit` query parameter to `GET /analytics/{project_slug}`. It applies to every breakdown `groupBy` and is ignored for `count` and `timeseries`. Default `50`, minimum `1`, maximum `500`. Rows stay sorted by clicks, highest first. `top_links` uses the same parameter in place of its hard-coded `20`.

This is the one contract change in this PRD. The dashboard should confirm it never shows more than 50 rows in a breakdown before this ships, or pass a larger `limit` where it does.

**Acceptance.**
- Every breakdown returns at most `limit` rows, sorted by clicks.
- `limit=0` or `limit=501` returns `422`.

### 6. Single-query project access check (P2)

**Problem.** Every authenticated project endpoint loads the project by slug, then checks membership in a second query: [`_get_project_or_403`](../../../be/routers/projectRouter.py), the analytics router, and billing's `_get_project`. Billing then loads the member's role in a third query for owner-only routes.

**Fix.** Add one CRUD function that returns the project and the caller's role in one query:

```python
select(Project, ProjectUsers.role)
.outerjoin(
    ProjectUsers,
    and_(ProjectUsers.project_id == Project.id, ProjectUsers.user_id == user_id),
)
.where(Project.slug == slug)
```

No row means `404`. A row with a `None` role means `403`. Owner-only routes compare the role. The three call sites use this function, and `is_project_member` is removed if nothing else uses it.

**Acceptance.**
- Every project, analytics and billing endpoint checks access in 1 query.
- `404` for an unknown slug, `403` for a non-member and `403` for a non-owner on owner-only billing routes, as today.

### 7. Link update response (P2)

**Problem.** [`update_project_link`](../../../be/routers/projectRouter.py) queries `LinkTag` directly in the router after `update_link` has already refreshed the link. That breaks the thin-router rule and costs an extra query. It also always returns `click_count: 0`, so the dashboard shows 0 clicks after any edit.

**Fix.** Have `update_link` return a `LinkResponse` with tags loaded through `selectinload` and the real click count. Do this alongside item 1, since both change `update_link`.

**Acceptance.**
- The `PATCH` response has the link's real tags and click count.
- The router contains no queries.

### 8. Check the click breakdown indexes (P3)

**Problem.** `ix_click_country`, `ix_click_device` and `ix_click_referer` lead with the breakdown column. Every analytics query filters on project and time range first, so these indexes are probably never used. Every click insert still has to update all three.

**Fix.** Run `EXPLAIN ANALYZE` on the PostgreSQL breakdown queries with realistic data. If none of the three indexes is used, drop them in a migration and update the index table in the [analytics PRD](analytics-prd.md). If any is used, keep it.

**Acceptance.**
- A decision for each index, backed by `EXPLAIN ANALYZE` output.

---

## Layering

All changes follow the existing rules in [`docs/CLAUDE.md`](../../CLAUDE.md):

- Query changes live in `crud/`.
- The GeoIP reader and quota logic stay in `services/`.
- Routers only parse parameters, call the access check and catch service exceptions.

---

## Rollout

1. **Item 1 on its own**, as soon as possible.
2. **Items 2–4** together. They don't change any response.
3. **Items 5–7** together. Coordinate item 5 with the frontend.
4. **Item 8** once there is enough production data to measure.

Only item 8 needs a migration. The developer generates and applies it:

```bash
cd be && uv run alembic revision --autogenerate -m "drop unused click indexes"
cd be && uv run alembic upgrade head
```

---

## Testing

The backend has no automated test suite, so each item is checked by hand against the acceptance criteria above. Count queries by setting `echo=True` on the engine in [`be/database.py`](../../../be/database.py) and reading the SQL log. For item 2, save the current responses for each `interval` before the change and compare them afterwards.

---

## Open questions

1. Is `50` the right default for breakdown `limit`, or should it match what the dashboard shows today?
2. Should the subscription lookup on the click path be cached for a short time? That would bring a click down to 2 queries, but changes to a plan would then take effect with a delay. It is out of scope here and worth deciding separately.
