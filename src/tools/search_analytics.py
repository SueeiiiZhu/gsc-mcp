"""Google Search Console Search Analytics API."""

from collections import Counter
from datetime import date
from urllib.parse import quote

import httpx

from src.credentials import load_service_account
from src.google_auth import get_google_access_token
from src.proxy_router import get_client, safe_json

_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
_GSC_BASE = "https://www.googleapis.com/webmasters/v3"
_MAX_ROWS_PER_PAGE = 25_000

# Valid group-by dimensions for the searchAnalytics.query endpoint.
_VALID_DIMENSIONS = {
    "query",
    "page",
    "country",
    "device",
    "date",
    "hour",
    "searchAppearance",
}


class DimensionError(ValueError):
    """Raised when requested GSC dimensions are invalid or unsupported together."""


def _validate_dimensions(dimensions: list[str]) -> None:
    """Validate a `dimensions` list against Search Console API constraints.

    Checks, in order:
      - non-empty
      - all names are recognized GSC dimensions
      - no duplicates (GSC does not allow grouping by the same dimension
        twice)
      - 'searchAppearance' is not combined with any other dimension —
        GSC requires it to be the *sole* dimension in a request; see
        `group_by_search_appearance()` for the supported two-step
        workaround to cross it with other dimensions.

    There is no limit on the number of distinct dimensions that may be
    combined (per Search Console's official documentation), so this
    intentionally does not cap `len(dimensions)`.

    Raises:
        DimensionError: if any of the above checks fail.
    """
    if not dimensions:
        raise DimensionError("dimensions must not be empty.")

    invalid = [d for d in dimensions if d not in _VALID_DIMENSIONS]
    if invalid:
        raise DimensionError(
            f"Invalid dimension(s): {invalid}. "
            f"Valid dimensions are: {sorted(_VALID_DIMENSIONS)}."
        )

    counts = Counter(dimensions)
    duplicates = sorted(d for d, count in counts.items() if count > 1)
    if duplicates:
        raise DimensionError(
            f"Duplicate dimension(s): {duplicates}. "
            "Each dimension may only be requested once per query."
        )

    if "searchAppearance" in dimensions and len(dimensions) > 1:
        raise DimensionError(
            "'searchAppearance' must be queried alone — Google Search "
            "Console does not allow it to be combined with other "
            "dimensions in the same request (400 error). Either call "
            "search_analytics() with dimensions=['searchAppearance'] by "
            "itself, or use the group_by_search_appearance() two-step "
            "helper (the 'gsc_search_appearance_breakdown' tool) to break "
            "down other dimensions within each search appearance type."
        )


def _validate_sub_dimensions(sub_dimensions: list[str]) -> None:
    """Validate the `sub_dimensions` used by `group_by_search_appearance()`.

    'searchAppearance' is implicit in that helper (applied as a filter, one
    type at a time) and must not be listed explicitly. The remaining checks
    (valid names, no duplicates) are the same constraints that apply to any
    GSC searchAnalytics.query `dimensions` array, since `sub_dimensions` is
    sent as-is as the `dimensions` field of the per-type filtered query —
    searchAppearance itself rides along as a `dimensionFilterGroups` filter
    rather than occupying a `dimensions` slot.
    """
    if "searchAppearance" in sub_dimensions:
        raise DimensionError(
            "'searchAppearance' is implicit in group_by_search_appearance() "
            "and must not be included in sub_dimensions — it is applied "
            "automatically as a per-type filter. Pass only the dimensions "
            "you want broken down within each search appearance type, "
            "e.g. ['query'] or ['page', 'device']."
        )
    _validate_dimensions(sub_dimensions)


async def _run_query(
    client: httpx.AsyncClient,
    token: str,
    site_url: str,
    start_date: str,
    end_date: str,
    dimensions: list[str],
    search_type: str,
    dimension_filter_groups: list[dict] | None,
    aggregation_type: str | None,
    data_state: str | None,
    row_limit: int | None,
    scope: str | None = None,
) -> list[dict]:
    """Run a paginated searchAnalytics.query call and return the raw rows.

    Shared by `search_analytics()` and `group_by_search_appearance()` so
    pagination/body-assembly logic lives in exactly one place. Returns the
    raw GSC row dicts (with 'keys' and the metrics provided by Google) —
    callers are responsible for shaping them into records.
    """
    encoded_site = quote(site_url, safe="")
    url = f"{_GSC_BASE}/sites/{encoded_site}/searchAnalytics/query"
    headers = {"Authorization": f"Bearer {token}"}

    all_rows: list[dict] = []
    start_row = 0

    while True:
        fetch_count = (
            min(row_limit - len(all_rows), _MAX_ROWS_PER_PAGE)
            if row_limit is not None
            else _MAX_ROWS_PER_PAGE
        )
        if row_limit is not None and fetch_count <= 0:
            break

        body: dict = {
            "startDate": start_date,
            "endDate": end_date,
            "dimensions": dimensions,
            "type": search_type,
            "rowLimit": fetch_count,
            "startRow": start_row,
        }
        if dimension_filter_groups:
            body["dimensionFilterGroups"] = dimension_filter_groups
        if aggregation_type:
            body["aggregationType"] = aggregation_type
        if data_state:
            body["dataState"] = data_state
        if scope is not None:
            body["scope"] = scope

        r = await client.post(url, headers=headers, json=body)
        r.raise_for_status()
        rows = safe_json(r).get("rows", [])
        all_rows.extend(rows)

        if len(rows) < fetch_count:
            break
        if row_limit is not None and len(all_rows) >= row_limit:
            break
        start_row += len(rows)

    return all_rows


def _row_to_record(row: dict, dimensions: list[str]) -> dict:
    """Map a raw GSC row (`keys` + metrics) onto a `dimensions`-keyed record."""
    keys = row.get("keys", [])
    record: dict = dict(zip(dimensions, keys))
    record["clicks"] = row.get("clicks")
    record["impressions"] = row.get("impressions")
    ctr = row.get("ctr")
    position = row.get("position")
    record["ctr"] = round(ctr, 6) if ctr is not None else None
    record["position"] = round(position, 2) if position is not None else None
    return record


async def search_analytics(
    site_url: str,
    start_date: str,
    end_date: str,
    dimensions: list[str] | None = None,
    search_type: str = "web",
    dimension_filter_groups: list[dict] | None = None,
    aggregation_type: str | None = None,
    data_state: str | None = None,
    row_limit: int | None = None,
    scope: str | None = None,
) -> dict:
    """Query Search Console search analytics for a site.

    Returns clicks, impressions, CTR, and average position broken down
    by the requested dimensions. Missing metrics are returned as null.
    Paginates automatically.

    Supports any combination of dimensions from {query, page, country,
    device, date, hour, searchAppearance} — e.g. query x device or
    page x country for non-conversion-report breakdowns; there is no
    limit on how many may be combined, but each may only appear once.
    The one exception is 'searchAppearance', which the GSC API requires
    to be queried alone; see `group_by_search_appearance()` if you need
    it crossed with other dimensions.

    Raises:
        DimensionError: if `dimensions` is invalid — see
            `_validate_dimensions()`.
    """
    if dimensions is None:
        dimensions = ["query", "page", "date"]

    supports_scope = search_type in {"web", "webMultimodal", "discover"}
    if scope == "generativeAi":
        # Based on third-party reports, assume Google rejects grouping and
        # filtering by query and searchAppearance for this scope.
        unsupported_dimensions = {"query", "searchAppearance"}
        if unsupported_dimensions.intersection(dimensions):
            raise DimensionError(
                "scope='generativeAi' cannot group by query or searchAppearance. "
                "Choose dimensions from page, country, device, date, and hour. "
                "(restriction based on reported API behaviour)"
            )
        for group in dimension_filter_groups or []:
            for dimension_filter in group.get("filters", []):
                dimension = dimension_filter.get("dimension")
                if dimension in unsupported_dimensions:
                    raise DimensionError(
                        f"scope='generativeAi' cannot filter by {dimension}. "
                        "(restriction based on reported API behaviour)"
                    )
        if date.fromisoformat(start_date) < date(2026, 5, 18):
            raise ValueError(
                "scope='generativeAi' requires startDate on or after 2026-05-18."
            )

        if not supports_scope:
            raise ValueError(
                f"scope={scope!r} is not supported with searchType={search_type!r}."
            )

    _validate_dimensions(dimensions)

    sa_info = load_service_account()
    token = await get_google_access_token(sa_info, _SCOPE)

    async with get_client(timeout=60) as client:
        raw_rows = await _run_query(
            client=client,
            token=token,
            site_url=site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=dimensions,
            search_type=search_type,
            dimension_filter_groups=dimension_filter_groups,
            aggregation_type=aggregation_type,
            data_state=data_state,
            row_limit=row_limit,
            scope=None if scope == "overall" and not supports_scope else scope,
        )

    all_rows = [_row_to_record(row, dimensions) for row in raw_rows]

    result = {
        "siteUrl": site_url,
        "dateRange": {"startDate": start_date, "endDate": end_date},
        "searchType": search_type,
        "scope": scope if scope is not None else "overall",
        "dimensions": dimensions,
        "rowCount": len(all_rows),
        "data": all_rows,
    }
    if scope == "generativeAi":
        result["notes"] = (
            "Google does not provide position for generativeAi. "
            "generativeAi is a subset of overall. Do not sum the two scopes."
        )
    return result


async def group_by_search_appearance(
    site_url: str,
    start_date: str,
    end_date: str,
    sub_dimensions: list[str],
    search_type: str = "web",
    row_limit: int | None = None,
    aggregation_type: str | None = None,
    data_state: str | None = None,
) -> dict:
    """Break down search analytics by searchAppearance type, crossed with other dimensions.

    Google Search Console requires 'searchAppearance' to be the *only*
    dimension in a searchAnalytics.query request, so it cannot be combined
    with e.g. query/page/device in a single call. This helper implements
    Google's documented two-step workaround:

      1. Query with dimensions=['searchAppearance'] to enumerate the
         search appearance types present in the date range (e.g. AMP_BLUE_LINK,
         RICHCARD, VIDEO, ...).
      2. For each type found, run a second query filtered to that type
         (dimensionFilterGroups: searchAppearance equals <type>), grouped
         by `sub_dimensions`.

    Each output row is tagged with its `searchAppearance` type alongside
    the requested `sub_dimensions` and the usual metrics. Intended for
    auxiliary/technical-SEO breakdowns (e.g. which queries drive rich
    result impressions) rather than standard conversion reporting.

    Args:
        sub_dimensions: Dimensions to break down within each search
            appearance type, e.g. ['query'] or ['page', 'device'].
            Must not include 'searchAppearance' itself (it's implicit);
            no duplicate dimensions.
        row_limit: Caps the total number of *data* rows across all
            search appearance types combined (not the type-enumeration
            step, which is always fetched in full).

    Raises:
        DimensionError: if `sub_dimensions` is invalid — see
            `_validate_sub_dimensions()`.
    """
    _validate_sub_dimensions(sub_dimensions)

    sa_info = load_service_account()
    token = await get_google_access_token(sa_info, _SCOPE)

    result_dimensions = ["searchAppearance", *sub_dimensions]
    all_rows: list[dict] = []

    async with get_client(timeout=60) as client:
        # Step 1: enumerate the search appearance types present.
        appearance_rows = await _run_query(
            client=client,
            token=token,
            site_url=site_url,
            start_date=start_date,
            end_date=end_date,
            dimensions=["searchAppearance"],
            search_type=search_type,
            dimension_filter_groups=None,
            aggregation_type=aggregation_type,
            data_state=data_state,
            row_limit=None,
        )
        appearance_types = [
            row["keys"][0] for row in appearance_rows if row.get("keys")
        ]

        # Step 2: for each type, filter + query sub_dimensions.
        for appearance_type in appearance_types:
            remaining = (
                row_limit - len(all_rows) if row_limit is not None else None
            )
            if remaining is not None and remaining <= 0:
                break

            filter_groups = [
                {
                    "groupType": "and",
                    "filters": [
                        {
                            "dimension": "searchAppearance",
                            "operator": "equals",
                            "expression": appearance_type,
                        }
                    ],
                }
            ]
            type_rows = await _run_query(
                client=client,
                token=token,
                site_url=site_url,
                start_date=start_date,
                end_date=end_date,
                dimensions=sub_dimensions,
                search_type=search_type,
                dimension_filter_groups=filter_groups,
                aggregation_type=aggregation_type,
                data_state=data_state,
                row_limit=remaining,
            )
            for row in type_rows:
                record = {"searchAppearance": appearance_type}
                record.update(_row_to_record(row, sub_dimensions))
                all_rows.append(record)

    return {
        "siteUrl": site_url,
        "dateRange": {"startDate": start_date, "endDate": end_date},
        "searchType": search_type,
        "dimensions": result_dimensions,
        "appearanceTypes": appearance_types,
        "rowCount": len(all_rows),
        "data": all_rows,
    }
