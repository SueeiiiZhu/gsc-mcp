"""Tests for src/tools/search_analytics.py.

Covers:
  - `_validate_dimensions()` / `_validate_sub_dimensions()` — pure logic,
    no network required.
  - `search_analytics()` and `group_by_search_appearance()` — HTTP layer
    mocked out, asserting the request shapes and result shaping.
"""

from __future__ import annotations

import pytest

from src.tools import search_analytics as sa


# ---------------------------------------------------------------------------
# Fakes for the HTTP layer
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return {"rows": self._rows}


class _FakeAsyncClient:
    """Stand-in for httpx.AsyncClient used as an async context manager."""

    def __init__(self, responses: list[list[dict]]):
        self._responses = list(responses)
        self.requests: list[dict] = []

    async def post(self, url, headers=None, json=None):
        self.requests.append({"url": url, "headers": headers, "json": json})
        rows = self._responses.pop(0)
        return _FakeResponse(rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


@pytest.fixture(autouse=True)
def _patch_auth(monkeypatch):
    """All tests skip real credential loading / token exchange."""

    async def _fake_token(sa_info, scope):
        return "fake-token"

    monkeypatch.setattr(sa, "load_service_account", lambda: {"client_email": "x"})
    monkeypatch.setattr(sa, "get_google_access_token", _fake_token)


def _patch_client(monkeypatch, responses: list[list[dict]]) -> _FakeAsyncClient:
    fake_client = _FakeAsyncClient(responses)
    monkeypatch.setattr(sa, "get_client", lambda **kwargs: fake_client)
    return fake_client


# ---------------------------------------------------------------------------
# _validate_dimensions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dimensions",
    [
        ["query", "page", "date"],  # default combination
        ["query", "device"],
        ["page", "country", "device"],
        ["searchAppearance"],  # alone is fine
        ["date"],
    ],
)
def test_validate_dimensions_accepts_valid_combinations(dimensions):
    sa._validate_dimensions(dimensions)  # should not raise


def test_validate_dimensions_rejects_empty():
    with pytest.raises(sa.DimensionError):
        sa._validate_dimensions([])


def test_validate_dimensions_rejects_unknown_name():
    with pytest.raises(sa.DimensionError) as exc_info:
        sa._validate_dimensions(["query", "not_a_real_dimension"])
    msg = str(exc_info.value)
    assert "not_a_real_dimension" in msg
    assert "query" in msg  # lists the valid set as guidance


def test_validate_dimensions_rejects_duplicates():
    with pytest.raises(sa.DimensionError) as exc_info:
        sa._validate_dimensions(["query", "query", "page"])
    msg = str(exc_info.value)
    assert "duplicate" in msg.lower()
    assert "query" in msg


def test_validate_dimensions_accepts_many_dimensions_no_upper_limit():
    """GSC has no upper limit on the number of dimensions combined (only
    'searchAppearance' must be queried alone) — regression guard against
    reintroducing a fabricated dimension-count cap."""
    sa._validate_dimensions(["query", "page", "country", "device", "date", "hour"])


def test_validate_dimensions_accepts_hour():
    sa._validate_dimensions(["hour"])
    sa._validate_dimensions(["query", "hour"])


def test_validate_dimensions_rejects_search_appearance_mixed_with_others():
    with pytest.raises(sa.DimensionError) as exc_info:
        sa._validate_dimensions(["searchAppearance", "query"])
    msg = str(exc_info.value)
    assert "searchAppearance" in msg
    assert "alone" in msg.lower() or "sole" in msg.lower()
    assert "group_by_search_appearance" in msg


def test_validate_dimensions_search_appearance_with_two_others_still_rejected():
    """Regression: also catches the >2-other-dims case, not just exactly 2 total."""
    with pytest.raises(sa.DimensionError):
        sa._validate_dimensions(["searchAppearance", "query", "device"])


# ---------------------------------------------------------------------------
# _validate_sub_dimensions
# ---------------------------------------------------------------------------


def test_validate_sub_dimensions_accepts_valid():
    sa._validate_sub_dimensions(["query"])
    sa._validate_sub_dimensions(["page", "device"])


def test_validate_sub_dimensions_accepts_many_dimensions_no_upper_limit():
    """Same no-cap guarantee as `_validate_dimensions` — sub_dimensions is
    sent as-is as the `dimensions` field of the per-type filtered query."""
    sa._validate_sub_dimensions(["query", "page", "country", "device", "hour"])


def test_validate_sub_dimensions_rejects_search_appearance():
    with pytest.raises(sa.DimensionError) as exc_info:
        sa._validate_sub_dimensions(["searchAppearance", "query"])
    msg = str(exc_info.value)
    assert "searchAppearance" in msg
    assert "implicit" in msg.lower()


def test_validate_sub_dimensions_rejects_duplicates():
    with pytest.raises(sa.DimensionError):
        sa._validate_sub_dimensions(["query", "query"])


@pytest.mark.parametrize(
    ("metrics", "expected_ctr", "expected_position"),
    [
        pytest.param({"ctr": None, "position": 1.0}, None, 1.0, id="null-ctr"),
        pytest.param({"ctr": 0.5, "position": None}, 0.5, None, id="null-position"),
        pytest.param(
            {"ctr": 0.12345678, "position": 12.3456},
            0.123457,
            12.35,
            id="rounded-metrics",
        ),
        pytest.param({}, None, None, id="missing-metrics"),
    ],
)
def test_row_to_record_maps_ctr_and_position(metrics, expected_ctr, expected_position):
    record = sa._row_to_record(metrics, [])

    assert record["ctr"] == expected_ctr
    assert record["position"] == expected_position


# ---------------------------------------------------------------------------
# search_analytics() — default behavior unchanged, validation wired in
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_analytics_default_dimensions_no_validation_error(monkeypatch):
    fake_client = _patch_client(
        monkeypatch,
        responses=[
            [
                {
                    "keys": ["some query", "/page", "2026-01-01"],
                    "clicks": 3,
                    "impressions": 10,
                    "ctr": 0.3,
                    "position": 4.5,
                }
            ]
        ],
    )

    result = await sa.search_analytics(
        site_url="sc-domain:example.com",
        start_date="2026-01-01",
        end_date="2026-01-07",
    )

    assert result["dimensions"] == ["query", "page", "date"]
    assert result["rowCount"] == 1
    assert result["data"][0]["query"] == "some query"
    assert result["data"][0]["clicks"] == 3
    # single page fetched since fewer rows than page size were returned
    assert len(fake_client.requests) == 1
    assert fake_client.requests[0]["json"]["dimensions"] == ["query", "page", "date"]


@pytest.mark.asyncio
async def test_search_analytics_raises_before_any_http_call(monkeypatch):
    fake_client = _patch_client(monkeypatch, responses=[])

    with pytest.raises(sa.DimensionError):
        await sa.search_analytics(
            site_url="sc-domain:example.com",
            start_date="2026-01-01",
            end_date="2026-01-07",
            dimensions=["searchAppearance", "query"],
        )

    assert fake_client.requests == []  # validation short-circuits before any request


@pytest.mark.asyncio
async def test_search_analytics_accepts_five_dimensions_and_passes_through(
    monkeypatch,
):
    """Regression guard: GSC has no fixed dimension-count cap, so a 5-way
    combination must be accepted and forwarded to the request body as-is."""
    five_dims = ["query", "page", "country", "device", "date"]
    fake_client = _patch_client(
        monkeypatch,
        responses=[
            [
                {
                    "keys": ["some query", "/page", "us", "MOBILE", "2026-01-01"],
                    "clicks": 1,
                    "impressions": 2,
                    "ctr": 0.5,
                    "position": 3.0,
                }
            ]
        ],
    )

    result = await sa.search_analytics(
        site_url="sc-domain:example.com",
        start_date="2026-01-01",
        end_date="2026-01-07",
        dimensions=five_dims,
    )

    assert result["dimensions"] == five_dims
    assert result["data"][0]["device"] == "MOBILE"
    assert fake_client.requests[0]["json"]["dimensions"] == five_dims


@pytest.mark.asyncio
async def test_search_analytics_paginates_across_multiple_pages(monkeypatch):
    """A full first page (== _MAX_ROWS_PER_PAGE rows) must trigger a second
    fetch, and the merged result must include rows from both pages. This is
    the core pagination behavior of `_run_query()` and previously had zero
    test coverage."""
    page_size = sa._MAX_ROWS_PER_PAGE
    first_page = [
        {
            "keys": [f"query-{i}"],
            "clicks": 1,
            "impressions": 1,
            "ctr": 0.1,
            "position": 1.0,
        }
        for i in range(page_size)
    ]
    second_page = [
        {
            "keys": ["query-last"],
            "clicks": 2,
            "impressions": 2,
            "ctr": 0.2,
            "position": 2.0,
        }
    ]
    fake_client = _patch_client(monkeypatch, responses=[first_page, second_page])

    result = await sa.search_analytics(
        site_url="sc-domain:example.com",
        start_date="2026-01-01",
        end_date="2026-01-07",
        dimensions=["query"],
    )

    assert len(fake_client.requests) == 2
    assert fake_client.requests[0]["json"]["startRow"] == 0
    assert fake_client.requests[0]["json"]["rowLimit"] == page_size
    assert fake_client.requests[1]["json"]["startRow"] == page_size
    assert fake_client.requests[1]["json"]["rowLimit"] == page_size

    assert result["rowCount"] == page_size + 1
    assert result["data"][0]["query"] == "query-0"
    assert result["data"][-1]["query"] == "query-last"


# ---------------------------------------------------------------------------
# group_by_search_appearance() — two-step request flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_by_search_appearance_two_step_flow(monkeypatch):
    fake_client = _patch_client(
        monkeypatch,
        responses=[
            # Step 1: enumerate appearance types.
            [{"keys": ["AMP_BLUE_LINK"]}, {"keys": ["RICHCARD"]}],
            # Step 2a: sub_dimensions for AMP_BLUE_LINK.
            [
                {
                    "keys": ["amp query"],
                    "clicks": 5,
                    "impressions": 20,
                    "ctr": 0.25,
                    "position": 2.1,
                }
            ],
            # Step 2b: sub_dimensions for RICHCARD.
            [
                {
                    "keys": ["rich query"],
                    "clicks": 7,
                    "impressions": 30,
                    "ctr": 0.23,
                    "position": 1.4,
                }
            ],
        ],
    )

    result = await sa.group_by_search_appearance(
        site_url="sc-domain:example.com",
        start_date="2026-01-01",
        end_date="2026-01-07",
        sub_dimensions=["query"],
    )

    assert result["appearanceTypes"] == ["AMP_BLUE_LINK", "RICHCARD"]
    assert result["dimensions"] == ["searchAppearance", "query"]
    assert result["rowCount"] == 2
    assert result["data"][0] == {
        "searchAppearance": "AMP_BLUE_LINK",
        "query": "amp query",
        "clicks": 5,
        "impressions": 20,
        "ctr": 0.25,
        "position": 2.1,
    }
    assert result["data"][1]["searchAppearance"] == "RICHCARD"

    # Exactly 3 HTTP calls: 1 enumeration + 2 per-type queries.
    assert len(fake_client.requests) == 3

    step1_body = fake_client.requests[0]["json"]
    assert step1_body["dimensions"] == ["searchAppearance"]
    assert "dimensionFilterGroups" not in step1_body
    # The enumeration step is always fetched in full (rowLimit=None passed
    # through to _run_query), regardless of the caller's row_limit.
    assert step1_body["rowLimit"] == sa._MAX_ROWS_PER_PAGE

    step2a_body = fake_client.requests[1]["json"]
    assert step2a_body["dimensions"] == ["query"]
    assert step2a_body["dimensionFilterGroups"] == [
        {
            "groupType": "and",
            "filters": [
                {
                    "dimension": "searchAppearance",
                    "operator": "equals",
                    "expression": "AMP_BLUE_LINK",
                }
            ],
        }
    ]

    step2b_body = fake_client.requests[2]["json"]
    assert step2b_body["dimensionFilterGroups"][0]["filters"][0]["expression"] == (
        "RICHCARD"
    )


@pytest.mark.asyncio
async def test_group_by_search_appearance_rejects_invalid_sub_dimensions(monkeypatch):
    fake_client = _patch_client(monkeypatch, responses=[])

    with pytest.raises(sa.DimensionError):
        await sa.group_by_search_appearance(
            site_url="sc-domain:example.com",
            start_date="2026-01-01",
            end_date="2026-01-07",
            sub_dimensions=["searchAppearance"],
        )

    assert fake_client.requests == []


@pytest.mark.asyncio
async def test_group_by_search_appearance_respects_row_limit_across_types(monkeypatch):
    fake_client = _patch_client(
        monkeypatch,
        responses=[
            [{"keys": ["AMP_BLUE_LINK"]}, {"keys": ["RICHCARD"]}],
            [
                {
                    "keys": ["amp query"],
                    "clicks": 5,
                    "impressions": 20,
                    "ctr": 0.25,
                    "position": 2.1,
                }
            ],
            # Second type's query should be skipped entirely once row_limit
            # is already satisfied by the first type.
        ],
    )

    result = await sa.group_by_search_appearance(
        site_url="sc-domain:example.com",
        start_date="2026-01-01",
        end_date="2026-01-07",
        sub_dimensions=["query"],
        row_limit=1,
    )

    assert result["rowCount"] == 1
    # Only the enumeration call + one per-type call; second type skipped.
    assert len(fake_client.requests) == 2
    # The enumeration step's rowLimit must stay at the full page size even
    # though the caller passed a much smaller row_limit=1 — that cap only
    # applies to the per-type data queries in step 2.
    assert fake_client.requests[0]["json"]["rowLimit"] == sa._MAX_ROWS_PER_PAGE
    assert fake_client.requests[1]["json"]["rowLimit"] == 1


# ---------------------------------------------------------------------------
# search_analytics() — scope and optional metrics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_args", [{}, {"scope": "overall"}], ids=["omitted", "explicit"])
async def test_search_analytics_overall_scope_request_body(monkeypatch, scope_args):
    fake_client = _patch_client(
        monkeypatch,
        responses=[
            [
                {"keys": ["/first"], "ctr": 0.1234567},
                {"keys": ["/second"], "position": 4.567},
            ]
        ],
    )
    filters = [
        {
            "groupType": "and",
            "filters": [
                {"dimension": "query", "operator": "equals", "expression": "shoe"}
            ],
        }
    ]

    result = await sa.search_analytics(
        site_url="sc-domain:example.com",
        start_date="2026-01-01",
        end_date="2026-01-07",
        dimensions=["page"],
        dimension_filter_groups=filters,
        aggregation_type="byPage",
        data_state="final",
        row_limit=10,
        **scope_args,
    )

    assert len(fake_client.requests) == 1
    assert list(fake_client.requests[0]["json"].items()) == [
        ("startDate", "2026-01-01"),
        ("endDate", "2026-01-07"),
        ("dimensions", ["page"]),
        ("type", "web"),
        ("rowLimit", 10),
        ("startRow", 0),
        ("dimensionFilterGroups", filters),
        ("aggregationType", "byPage"),
        ("dataState", "final"),
    ] + list(scope_args.items())
    assert result["scope"] == "overall"
    assert "notes" not in result
    assert result["data"][0]["position"] is None
    assert result["data"][0]["ctr"] == 0.123457
    assert result["data"][1]["position"] == 4.57
    assert result["data"][1]["ctr"] is None


@pytest.mark.asyncio
async def test_search_analytics_overall_scope_with_image(monkeypatch):
    fake_client = _patch_client(monkeypatch, responses=[[]])

    result = await sa.search_analytics(
        site_url="sc-domain:example.com",
        start_date="2026-05-18",
        end_date="2026-05-20",
        dimensions=["page"],
        search_type="image",
        scope="overall",
    )

    assert len(fake_client.requests) == 1
    body = fake_client.requests[0]["json"]
    assert body["type"] == "image"
    assert "scope" not in body
    assert result["scope"] == "overall"


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", ["web", "discover"])
async def test_search_analytics_generative_ai_accepts_first_available_date(
    monkeypatch, search_type
):
    dimensions = ["page", "country", "device", "date", "hour"]
    fake_client = _patch_client(
        monkeypatch,
        responses=[[{"keys": ["/page", "usa", "MOBILE", "2026-05-18", "12"]}]],
    )

    result = await sa.search_analytics(
        site_url="sc-domain:example.com",
        start_date="2026-05-18",
        end_date="2026-05-20",
        dimensions=dimensions,
        search_type=search_type,
        scope="generativeAi",
    )

    assert len(fake_client.requests) == 1
    body = fake_client.requests[0]["json"]
    assert body["scope"] == "generativeAi"
    assert body["startDate"] == "2026-05-18"
    assert body["type"] == search_type
    assert body["dimensions"] == dimensions
    assert result["scope"] == "generativeAi"
    assert "position" in result["notes"].lower()
    assert "subset of overall" in result["notes"]
    assert "Do not sum" in result["notes"]
    assert result["data"][0]["position"] is None


@pytest.fixture
def _fail_on_auth_or_http(monkeypatch):
    def fail_on_external_access(*args, **kwargs):
        pytest.fail("Invalid scope combinations must fail before auth or HTTP")

    monkeypatch.setattr(sa, "load_service_account", fail_on_external_access)
    monkeypatch.setattr(sa, "get_google_access_token", fail_on_external_access)
    monkeypatch.setattr(sa, "get_client", fail_on_external_access)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "error_type", "invalid_value"),
    [
        pytest.param(
            {"dimensions": ["query"]}, sa.DimensionError, "query", id="query"
        ),
        pytest.param(
            {"dimensions": ["searchAppearance"]},
            sa.DimensionError,
            "searchAppearance",
            id="search-appearance",
        ),
        pytest.param({"search_type": "image"}, ValueError, "image", id="image"),
        pytest.param(
            {"start_date": "2026-05-17"}, ValueError, "2026-05-18", id="too-early"
        ),
    ],
)
async def test_search_analytics_rejects_invalid_scoped_arguments(
    _fail_on_auth_or_http, overrides, error_type, invalid_value
):
    arguments = {
        "start_date": "2026-05-18",
        "dimensions": ["page"],
        "scope": "generativeAi",
        **overrides,
    }

    with pytest.raises(error_type) as exc_info:
        await sa.search_analytics(
            site_url="sc-domain:example.com",
            end_date="2026-05-20",
            **arguments,
        )

    assert arguments["scope"] in str(exc_info.value)
    assert invalid_value in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("dimension", ["query", "searchAppearance"])
async def test_search_analytics_generative_ai_rejects_invalid_filters(
    _fail_on_auth_or_http, dimension
):
    filter_groups = [
        {
            "groupType": "and",
            "filters": [
                {
                    "dimension": filter_dimension,
                    "operator": "equals",
                    "expression": value,
                }
            ],
        }
        for filter_dimension, value in [("device", "MOBILE"), (dimension, "example")]
    ]

    with pytest.raises(sa.DimensionError) as exc_info:
        await sa.search_analytics(
            site_url="sc-domain:example.com",
            start_date="2026-05-18",
            end_date="2026-05-20",
            dimensions=["page"],
            dimension_filter_groups=filter_groups,
            scope="generativeAi",
        )

    assert "generativeAi" in str(exc_info.value)
    assert dimension in str(exc_info.value)
