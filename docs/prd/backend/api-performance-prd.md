# API Performance PRD (Backend)

**Status:** Items 1–7 done on branch `optimizations` (commits `225a313`, `6529990`). Item 8 is open, and the changes still need checking on PostgreSQL. Last updated 2026-12-25.

## Overview

A review of the FastAPI backend found several endpoints that do far more database and disk work than they need to. The worst cases sit on the two paths that grow with usage: the **redirect path** (every click on a short link) and the **analytics endpoint** (every dashboard chart). Neither causes problems at today's traffic, but both grow linearly with clicks, and the analytics timeseries in particular would fail outright on a busy project with `interval=all`.

This PRD lists each problem, the fix, and how to know it worked. It also covers a missing ownership check that was found during the same review. That check is a security fix, not an optimization.

No API response shapes change, except that analytics breakdowns gain a row limit (see [Breakdown row limits](#5-breakdown-row-limits-p2)).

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

## Status

| # | Item | Priority | Status | Commit |
| - | --- | --- | --- | --- |
| 1 | [Link ownership check](#1-link-ownership-check-on-update-and-delete-p0-security) | P0 | Done | `225a313` |
| 2 | [Timeseries aggregation in the database](#2-timeseries-aggregation-in-the-database-p1) | P1 | Done, needs PostgreSQL check | `225a313` |
| 3 | [Reuse one GeoIP reader](#3-reuse-one-geoip-reader-p1) | P1 | Done | `225a313` |
| 4 | [Fewer queries per click](#4-fewer-queries-per-click-p1) | P1 | Done, needs PostgreSQL check | `225a313` |
| 5 | [Breakdown row limits](#5-breakdown-row-limits-p2) | P2 | Done | `225a313` |
| 6 | [Single-query project access check](#6-single-query-project-access-check-p2) | P2 | Done | `225a313` |
| 7 | [Link update response](#7-link-update-response-p2) | P2 | Done | `6529990` |
| 8 | [Check the click breakdown indexes](#8-check-the-click-breakdown-indexes-p3) | P3 | Open | — |

### Done before this PRD

These came out of the same review and were committed first.

| Change | Where | Effect |
| --- | --- | --- |
| `get_project_links` loads tags with `selectinload` and counts clicks with a correlated subquery | [`be/crud/link.py`](../../../be/crud/link.py) | The link list went from 1 + N queries to 2, and clicks are only counted for the links on the current page |
| Index `ix_link_project_created` on `link(project_id, created_at)` | [`be/models/link.py`](../../../be/models/link.py), migration `51b0d418d0cc` | Covers the project filter and the newest-first sort used by the link list and analytics |

---

## Work items

### 1. Link ownership check on update and delete (P0, security)

**Status.** Done in `225a313`.

**Problem.** `PATCH` and `DELETE /projects/{project_slug}/links/{link_id}` checked that the caller was a member of `project_slug`. They then called [`update_link`](../../../be/crud/link.py) and [`delete_link`](../../../be/crud/link.py), which loaded the link by `link_id` alone. A member of any project could edit or delete a link in any other project if they knew its UUID.

**Fix.** Both CRUD functions take a `project_id` and load the link through `_get_project_link`, which matches `Link.id == link_id AND Link.project_id == project_id`. A link in another project returns `404 Link not found`, the same response as a link that does not exist, so the endpoint does not reveal which UUIDs are valid.

**Acceptance.**
- A member of project A gets `404` when they `PATCH` or `DELETE` a link that belongs to project B, and the link is unchanged.
- Updating and deleting a link in your own project still works.

### 2. Timeseries aggregation in the database (P1)

**Status.** Done in `225a313`. Verified on SQLite; still needs checking on PostgreSQL.

**Problem.** `get_timeseries_raw` in [`crud/analytics.py`](../../../be/crud/analytics.py) selected the `created_at` of every matching click, and `_bucket_timeseries` in [`analytics_service.py`](../../../be/services/analytics_service.py) counted them in a Python loop. Memory use and response time grew with the number of clicks in the window. With `interval=all`, that was every click the project had ever had.

**Fix.** `get_timeseries` groups by the truncated timestamp in SQL and returns `(bucket, count)` rows.

| Dialect | Hour bucket | Day bucket |
| --- | --- | --- |
| PostgreSQL | `date_trunc('hour', created_at)` | `date_trunc('day', created_at)` |
| SQLite (dev) | `strftime('%Y-%m-%d %H:00:00', created_at)` | `strftime('%Y-%m-%d 00:00:00', created_at)` |

The expression is chosen from `db.bind.dialect.name`, the same way [`crud/billing.py`](../../../be/crud/billing.py) picks its insert function. SQLite returns strings, which the CRUD function parses to `datetime`. `_fill_timeseries` in the service adds the empty hours and days with `clicks: 0`.

**Implementation note.** On PostgreSQL, the `'hour'` / `'day'` unit is written into the SQL as a literal, not passed as a bound parameter. PostgreSQL treats two bound parameters as different expressions even when their values match, so a bound unit in both `SELECT` and `GROUP BY` fails the grouping check.

**Acceptance.**
- The response for every `interval` and filter combination is identical to the previous implementation.
- The query returns at most one row per bucket: 24 rows for `24h`, and at most 90 rows for `90d`.
- Works on both PostgreSQL and SQLite.

### 3. Reuse one GeoIP reader (P1)

**Status.** Done in `225a313`.

**Problem.** `_resolve_geo` in [`link_service.py`](../../../be/services/link_service.py) opened a new `geoip2.database.Reader` for every click, which opened and mapped the GeoLite2 database file each time.

**Fix.** `_get_geo_reader` opens the reader on first use and keeps it at module level, behind a lock so two threads cannot open it at once. `geoip2`'s reader is safe to share across the executor threads `record_click` already uses. If the file is missing or fails to open, clicks record `"unknown"` and the next click tries again, so a missing file does not take down redirects.

**Acceptance.**
- The database file is opened once per process, not once per click.
- Clicks still record the correct country, city and country code.
- With `GEOIP_DB_PATH` pointing at a missing file, redirects still work and clicks record `"unknown"`.

### 4. Fewer queries per click (P1)

**Status.** Done in `225a313`. Verified on SQLite; still needs checking on PostgreSQL.

**Problem.** Recording one click on a project link ran 5 queries:

| # | Query | Source |
| - | --- | --- |
| 1 | Select the project subscription | `get_plan` in [`entitlements.py`](../../../be/services/entitlements.py) |
| 2 | `INSERT … ON CONFLICT DO NOTHING` on the usage row | `ensure_usage_row` in [`crud/billing.py`](../../../be/crud/billing.py) |
| 3 | `UPDATE` the usage counter if below the limit | `increment_usage_if_below` |
| 4 | Insert the click and commit | `create_click` in [`crud/click.py`](../../../be/crud/click.py) |
| 5 | `SELECT` to refresh the click | `create_click` |

The usage row exists for every click after the first in a period, so query 2 almost always did nothing. Nothing read the refreshed click, so query 5 was wasted.

**Fix.**
- `_consume` runs the `UPDATE` first. Only when it matches no row (the row is missing, or the limit is reached) does it run the `ON CONFLICT DO NOTHING` insert and the `UPDATE` again.
- `create_click` no longer refreshes or returns the click.

`reserve_link` uses the same `_consume`, so creating a link gets the same saving.

**Result.**

| Case | Before | After |
| --- | --- | --- |
| Click within quota | 5 | 3 |
| First click of a billing period | 5 | 5 |
| Click over the quota | 5 | 4 |

**Acceptance.**
- A click on a project link within quota runs 3 queries: subscription, update, click insert.
- The first click of a new period still creates the usage row and counts.
- Clicks over the quota are still dropped, and links over the quota still return `402`.
- Two simultaneous first clicks of a period do not lose a count or raise an error. The `ON CONFLICT DO NOTHING` insert handles this race and must stay.

### 5. Breakdown row limits (P2)

**Status.** Done in `225a313`. The [analytics PRD](analytics-prd.md) documents the new parameter.

**Problem.** Every breakdown in [`crud/analytics.py`](../../../be/crud/analytics.py) except `top_links` returned every distinct value in the window. Referrer hosts and cities can run into the thousands.

**Fix.** `GET /analytics/{project_slug}` takes an optional `limit` query parameter. It applies to every breakdown `groupBy` and is ignored for `count` and `timeseries`. Default `50`, minimum `1`, maximum `500`. Rows stay sorted by clicks, highest first. `top_links` uses the same parameter in place of its hard-coded `20`, so it now returns up to 50 links by default.

This is the one contract change in this PRD. The dashboard was checked before it shipped:
- The list widgets show at most 8 rows, so nothing visible changes.
- The browser, OS and device donut charts use every row they receive. They would only lose slices for a project with more than 50 distinct browsers or operating systems.
- The country filter picker lists every country with clicks (`interval: "all"`) so users can search it. It passes `limit: 250`, enough for every ISO 3166 country, so countries outside the top 50 stay selectable.

**Acceptance.**
- Every breakdown returns at most `limit` rows, sorted by clicks.
- `limit=0` or `limit=501` returns `422`.

### 6. Single-query project access check (P2)

**Status.** Done in `225a313`.

**Problem.** Every authenticated project endpoint loaded the project by slug, then checked membership in a second query: `_get_project_or_403` in [`projectRouter.py`](../../../be/routers/projectRouter.py), the analytics router, and `_get_project` in the billing router. Billing used `get_member_role` for its second query, so owner-only routes also took 2.

**Fix.** `get_project_with_role` in [`crud/project.py`](../../../be/crud/project.py) returns the project and the caller's role in one query:

```python
select(Project, ProjectUsers.role)
.outerjoin(
    ProjectUsers,
    and_(ProjectUsers.project_id == Project.id, ProjectUsers.user_id == user_id),
)
.where(Project.slug == slug)
```

No row means `404`. A row with a `None` role means `403`. Owner-only billing routes compare the role. All three routers use this function. `is_project_member` and `get_member_role` were removed. `get_project_by_slug` is still in `crud/project.py` but nothing calls it.

**Implementation note.** When analytics is filtered to one link (`linkId`), checking that the link belongs to the project is still a separate query. It only runs when that filter is set.

**Acceptance.**
- Every project, analytics and billing endpoint checks access in 1 query.
- `404` for an unknown slug, `403` for a non-member and `403` for a non-owner on owner-only billing routes, as before.

### 7. Link update response (P2)

**Status.** Done in `6529990`.

**Problem.** `update_project_link` in [`projectRouter.py`](../../../be/routers/projectRouter.py) queried `LinkTag` directly in the router after `update_link` had already refreshed the link. That broke the thin-router rule. It also always returned `click_count: 0`, so the dashboard showed 0 clicks after any edit.

**Fix.** `update_link` reloads the link with its tags and click count after saving and returns a `LinkResponse`. It shares the query (`_select_links_with_clicks`) and the response builder (`_to_link_response`) with `get_project_links`. The `PATCH` handler returns what `update_link` gives back.

The update takes the same number of queries as before; the change is that the response is correct.

**Acceptance.**
- The `PATCH` response has the link's real tags and click count.
- The router contains no queries.

### 8. Check the click breakdown indexes (P3)

**Status.** Open. Needs PostgreSQL with realistic data.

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

The plan was to ship item 1 on its own first. In practice, items 1–6 shipped together in `225a313` and item 7 followed in `6529990`, all on branch `optimizations`.

Before merging:

1. Check items 2 and 4 on PostgreSQL (see [Testing](#testing)).
2. Apply migration `51b0d418d0cc` if it is not already applied: `cd be && uv run alembic upgrade head`.

Item 8 comes later, once there is enough production data to measure. It is the only item that needs a migration:

```bash
cd be && uv run alembic revision --autogenerate -m "drop unused click indexes"
cd be && uv run alembic upgrade head
```

---

## Testing

The backend has no automated test suite. Items 1–7 were checked against their acceptance criteria with scripts against an in-memory SQLite database, counting queries with a SQLAlchemy `before_cursor_execute` listener:

| Item | What was checked |
| --- | --- |
| 1 | Cross-project update and delete return nothing and leave the link unchanged; own-project update and delete still work |
| 2 | 500 random clicks: SQL buckets match the old Python bucketing exactly for `24h` (hourly) and `7d` (daily) |
| 4 | Query counts for within-quota, first-of-period and over-quota clicks; over-quota clicks are refused |
| 5 | Every breakdown returns `limit` rows sorted by clicks; `count` and `timeseries` ignore it; `limit=0` and `limit=501` return `422` |
| 6 | `404`, `403` and owner-only `403` for every router, each in 1 query |
| 7 | Real tags and click count after URL-only, tag-replace and tag-clear updates; link list unchanged |

Still to check on PostgreSQL:

- `groupBy=timeseries` with `interval=24h` and `interval=7d`: confirms the inlined `date_trunc` unit and the bucket values.
- A click on a project link, and creating a link: confirms the reordered quota queries.

To count queries on PostgreSQL, set `echo=True` on the engine in [`be/database.py`](../../../be/database.py) and read the SQL log.

---

## Open questions

1. ~~Is `50` the right default for breakdown `limit`?~~ Kept at `50`: the dashboard's list widgets show at most 8 rows.
2. Should the subscription lookup on the click path be cached for a short time? That would bring a click down to 2 queries, but changes to a plan would then take effect with a delay. It is out of scope here and worth deciding separately.
