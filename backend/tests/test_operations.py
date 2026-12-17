"""Analytical correctness: every operation is checked against an independent pandas
computation on the raw sample CSV (ground truth), not against its own SQL.

Ratios (percent change, share of change, correlation) are rounded to 10 decimal places in
results; they are compared with an absolute tolerance of 1e-6."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from pydantic import TypeAdapter, ValidationError

from app.analytics.engine import AnalyticsEngine, EngineLimits
from app.analytics.operations import (
    AggregateOp,
    AnalysisOperation,
    ChangeDriversOp,
    CorrelationOp,
    DatasetSchema,
    DistributionOp,
    Filter,
    Metric,
    MissingValuesOp,
    OperationError,
    OutliersOp,
    Period,
    PeriodComparisonOp,
    RowsOp,
    TimeSeriesOp,
)
from tests.factories import SAMPLE_SALES, csv_bytes, load_dataset


@pytest.fixture(scope="module")
def truth() -> pd.DataFrame:
    frame = pd.read_csv(SAMPLE_SALES, parse_dates=["Order Date"])
    frame["Sales Channel"] = frame["Sales Channel"].replace("", pd.NA)
    return frame


def as_dict(rows: list[list[Any]], key: int = 0, value: int = 1) -> dict[Any, Any]:
    return {row[key]: row[value] for row in rows}


def test_aggregate_sum_by_region(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = AggregateOp(group_by=["region"], metrics=[Metric(agg="sum", column="revenue")])
    result = op.run(sales_engine, sales_schema)
    expected = truth.groupby("Region")["Revenue"].sum()
    got = as_dict(result.table.rows)
    assert set(got) == set(expected.index)
    for region, total in expected.items():
        assert got[region] == pytest.approx(total)
    # Sorted descending by the metric.
    values = [row[1] for row in result.table.rows]
    assert values == sorted(values, reverse=True)
    assert result.summary == {"group_count": 4, "groups_shown": 4}
    assert result.description == "Sum of Revenue by Region"


def test_aggregate_multiple_metrics_filters_and_limit(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = AggregateOp(
        group_by=["product"],
        metrics=[
            Metric(agg="count"),
            Metric(agg="mean", column="unit_price", alias="avg_price"),
            Metric(agg="count_distinct", column="region"),
        ],
        filters=[
            Filter(column="region", op="in", value=["West", "East"]),
            Filter(column="order_date", op="between", value=["2024-01-01", "2024-12-31"]),
        ],
        sort_by="row_count",
        limit=3,
    )
    result = op.run(sales_engine, sales_schema)
    subset = truth[
        truth["Region"].isin(["West", "East"])
        & truth["Order Date"].between("2024-01-01", "2024-12-31")
    ]
    expected = (
        subset.groupby("Product")
        .agg(n=("Order ID", "count"), price=("Unit Price", "mean"), regions=("Region", "nunique"))
        .sort_values("n", ascending=False)
    )
    assert result.table.row_count == 3
    for product, n, price, regions in result.table.rows:
        assert n == expected.loc[product, "n"]
        assert price == pytest.approx(expected.loc[product, "price"])
        assert regions == expected.loc[product, "regions"]
    assert [row[1] for row in result.table.rows] == list(expected["n"].head(3))
    assert result.summary["group_count"] == 6


def test_time_series_quarterly_revenue(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = TimeSeriesOp(
        date_column="order_date", grain="quarter", metrics=[Metric(agg="sum", column="revenue")]
    )
    result = op.run(sales_engine, sales_schema)
    expected = truth.groupby(truth["Order Date"].dt.to_period("Q"))["Revenue"].sum()
    assert [row[1] for row in result.table.rows] == [
        f"{p.year}-Q{p.quarter}" for p in expected.index
    ]
    assert result.table.rows[0][0] == "2023-01-01"
    for row, total in zip(result.table.rows, expected, strict=True):
        assert row[2] == pytest.approx(total)


def test_time_series_split_by_group_with_date_range(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = TimeSeriesOp(
        date_column="order_date",
        grain="month",
        metrics=[Metric(agg="sum", column="revenue")],
        group_by="region",
        max_groups=2,
        start=dt.date(2024, 7, 1),
        end=dt.date(2024, 9, 30),
    )
    result = op.run(sales_engine, sales_schema)
    window = truth[truth["Order Date"].between("2024-07-01", "2024-09-30")]
    top2 = window.groupby("Region")["Revenue"].sum().nlargest(2).index
    assert {row[2] for row in result.table.rows} == set(top2)
    assert {row[1] for row in result.table.rows} == {"2024-07", "2024-08", "2024-09"}
    for period_start, _, region, total in result.table.rows:
        month = window[
            (window["Region"] == region)
            & (window["Order Date"].dt.strftime("%Y-%m-01") == period_start)
        ]
        assert total == pytest.approx(month["Revenue"].sum())
    assert result.notes


def test_period_comparison_finds_the_planted_q3_decline(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = PeriodComparisonOp(
        date_column="order_date",
        metric=Metric(agg="sum", column="revenue"),
        baseline=Period(start=dt.date(2024, 4, 1), end=dt.date(2024, 6, 30)),
        current=Period(start=dt.date(2024, 7, 1), end=dt.date(2024, 9, 30)),
        breakdown="region",
    )
    result = op.run(sales_engine, sales_schema)
    q2 = truth[truth["Order Date"].between("2024-04-01", "2024-06-30")]
    q3 = truth[truth["Order Date"].between("2024-07-01", "2024-09-30")]
    assert result.summary["baseline_total"] == pytest.approx(q2["Revenue"].sum())
    assert result.summary["current_total"] == pytest.approx(q3["Revenue"].sum())
    total_change = q3["Revenue"].sum() - q2["Revenue"].sum()
    assert result.summary["change"] == pytest.approx(total_change)
    assert result.summary["pct_change"] == pytest.approx(
        total_change / q2["Revenue"].sum(), abs=1e-6
    )

    by_region = q3.groupby("Region")["Revenue"].sum() - q2.groupby("Region")["Revenue"].sum()
    rows = {row[0]: row for row in result.table.rows}
    for region, change in by_region.items():
        assert rows[region][3] == pytest.approx(change)
        assert rows[region][5] == pytest.approx(change / total_change, abs=1e-6)
    # Ground truth story: West is the largest negative contributor.
    assert min(result.table.rows, key=lambda r: r[3])[0] == "West"
    # Shares of change sum to 1 for an additive metric.
    assert sum(row[5] for row in result.table.rows) == pytest.approx(1.0, abs=1e-5)


Q2_2024 = Period(start=dt.date(2024, 4, 1), end=dt.date(2024, 6, 30))
Q3_2024 = Period(start=dt.date(2024, 7, 1), end=dt.date(2024, 9, 30))
REVENUE = Metric(agg="sum", column="revenue")


def test_change_drivers_ranks_the_planted_causes_first(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = ChangeDriversOp(
        date_column="order_date", metric=REVENUE, baseline=Q2_2024, current=Q3_2024
    )
    result = op.run(sales_engine, sales_schema)
    q2 = truth[truth["Order Date"].between("2024-04-01", "2024-06-30")]
    q3 = truth[truth["Order Date"].between("2024-07-01", "2024-09-30")]
    total = q3["Revenue"].sum() - q2["Revenue"].sum()
    assert result.summary["change"] == pytest.approx(total)
    assert result.summary["pct_change"] == pytest.approx(total / q2["Revenue"].sum(), abs=1e-9)

    by_dimension: dict[str, list[list[Any]]] = {}
    for row in result.table.rows:
        by_dimension.setdefault(row[0], []).append(row)
    assert set(by_dimension) == {"Region", "Product", "Category", "Sales Channel"}
    for label, rows in by_dimension.items():
        assert len(rows) <= 3
        base = q2.groupby(label, dropna=False)["Revenue"].sum()
        cur = q3.groupby(label, dropna=False)["Revenue"].sum()
        for _, segment, baseline, current, change, pct, share, size, gap in rows:
            key = float("nan") if segment is None else segment
            b, c = base.get(key, 0.0), cur.get(key, 0.0)
            assert (baseline, current, change) == pytest.approx((b, c, c - b))
            assert pct == pytest.approx((c - b) / b, abs=1e-9)
            assert share == pytest.approx((c - b) / total, abs=1e-9)
            assert size == pytest.approx(b / q2["Revenue"].sum(), abs=1e-9)
            assert gap == pytest.approx(share - size, abs=1e-9)
        changes = [abs(row[4]) for row in rows]
        assert changes == sorted(changes, reverse=True)

    # West fell far more than its size predicts, then Standing Desk; a segment that only
    # shrinks with the total (Online) ranks low even though its drop is large.
    order = list(by_dimension)
    assert order[:2] == ["Region", "Product"]
    assert by_dimension["Region"][0][1] == "West"
    assert by_dimension["Product"][0][1] == "Standing Desk"
    assert order[-1] == "Sales Channel"
    assert result.summary["largest_gap"] == "Region = West"


def test_change_drivers_with_chosen_columns_and_filters_matches_period_comparison(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema
) -> None:
    west = [Filter(column="region", op="eq", value="West")]
    drivers = ChangeDriversOp(
        date_column="order_date",
        metric=REVENUE,
        baseline=Q2_2024,
        current=Q3_2024,
        columns=["product", "product"],
        filters=west,
        top=10,
    ).run(sales_engine, sales_schema)
    comparison = PeriodComparisonOp(
        date_column="order_date",
        metric=REVENUE,
        baseline=Q2_2024,
        current=Q3_2024,
        breakdown="product",
        filters=west,
    ).run(sales_engine, sales_schema)
    assert [row[1:7] for row in drivers.table.rows] == comparison.table.rows
    assert drivers.table.rows[0][1] == "Standing Desk"
    assert drivers.summary["columns_compared"] == 1


def test_change_drivers_skips_unusable_columns_and_needs_an_additive_metric(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema
) -> None:
    with pytest.raises(OperationError, match="2 to 50"):
        ChangeDriversOp(
            date_column="order_date",
            metric=REVENUE,
            baseline=Q2_2024,
            current=Q3_2024,
            columns=["order_id"],
        ).run(sales_engine, sales_schema)
    mixed = ChangeDriversOp(
        date_column="order_date",
        metric=REVENUE,
        baseline=Q2_2024,
        current=Q3_2024,
        columns=["order_id", "region"],
    ).run(sales_engine, sales_schema)
    assert {row[0] for row in mixed.table.rows} == {"Region"}
    assert any("Order ID" in note for note in mixed.notes)
    with pytest.raises(OperationError, match="additive"):
        ChangeDriversOp(
            date_column="order_date",
            metric=Metric(agg="mean", column="revenue"),
            baseline=Q2_2024,
            current=Q3_2024,
        ).run(sales_engine, sales_schema)
    with pytest.raises(OperationError, match="must be boolean or categorical or text"):
        ChangeDriversOp(
            date_column="order_date",
            metric=REVENUE,
            baseline=Q2_2024,
            current=Q3_2024,
            columns=["units"],
        ).run(sales_engine, sales_schema)


def test_change_drivers_validates_from_tool_input() -> None:
    parsed = TypeAdapter(AnalysisOperation).validate_python(
        {
            "operation": "change_drivers",
            "date_column": "order_date",
            "metric": {"agg": "sum", "column": "revenue"},
            "baseline": {"start": "2024-04-01", "end": "2024-06-30"},
            "current": {"start": "2024-07-01", "end": "2024-09-30"},
        }
    )
    assert isinstance(parsed, ChangeDriversOp)
    with pytest.raises(ValidationError):
        TypeAdapter(AnalysisOperation).validate_python(
            {**parsed.model_dump(mode="json"), "columns": [f"c{i}" for i in range(9)]}
        )


def test_ratios_round_correctly_when_shown_as_percentages(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema
) -> None:
    # Q3 2023 to Q3 2024 is -17.05498%: stored to 6 decimals it was shown as -17.06%.
    result = PeriodComparisonOp(
        date_column="order_date",
        metric=Metric(agg="sum", column="revenue"),
        baseline=Period(start=dt.date(2023, 7, 1), end=dt.date(2023, 9, 30)),
        current=Period(start=dt.date(2024, 7, 1), end=dt.date(2024, 9, 30)),
        breakdown="region",
    ).run(sales_engine, sales_schema)
    west = next(row for row in result.table.rows if row[0] == "West")

    def as_percent(ratio: Any) -> str:
        # Round the printed digits, as a reader of the JSON does. round() on the float would hide
        # the bug, because the float nearest 17.055 is slightly below it.
        percent = abs(Decimal(str(ratio))) * 100
        return str(percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    assert as_percent(result.summary["pct_change"]) == "17.05"
    assert as_percent(west[4]) == "75.53"
    assert as_percent(west[5]) == "122.76"


def test_period_comparison_non_additive_metric_has_no_shares(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = PeriodComparisonOp(
        date_column="order_date",
        metric=Metric(agg="mean", column="revenue"),
        baseline=Period(start=dt.date(2024, 4, 1), end=dt.date(2024, 6, 30)),
        current=Period(start=dt.date(2024, 7, 1), end=dt.date(2024, 9, 30)),
        breakdown="product",
    )
    result = op.run(sales_engine, sales_schema)
    assert all(row[5] is None for row in result.table.rows)
    assert any("not additive" in note for note in result.notes)
    q3 = truth[truth["Order Date"].between("2024-07-01", "2024-09-30")]
    assert result.summary["current_total"] == pytest.approx(q3["Revenue"].mean())


def test_period_comparison_count_without_breakdown(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    op = PeriodComparisonOp(
        date_column="order_date",
        metric=Metric(agg="count"),
        baseline=Period(start=dt.date(2023, 7, 1), end=dt.date(2023, 9, 30)),
        current=Period(start=dt.date(2024, 7, 1), end=dt.date(2024, 9, 30)),
        filters=[Filter(column="product", op="eq", value="Standing Desk")],
    )
    result = op.run(sales_engine, sales_schema)
    desks = truth[truth["Product"] == "Standing Desk"]
    before = desks["Order Date"].between("2023-07-01", "2023-09-30").sum()
    after = desks["Order Date"].between("2024-07-01", "2024-09-30").sum()
    assert result.table.rows[0][:3] == [before, after, after - before]


def test_distribution_matches_numpy_histogram(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    import numpy as np

    result = DistributionOp(column="revenue", bins=10).run(sales_engine, sales_schema)
    counts, edges = np.histogram(truth["Revenue"], bins=10)
    assert [row[2] for row in result.table.rows] == list(counts)
    assert [row[0] for row in result.table.rows] == pytest.approx(list(edges[:-1]))
    assert result.summary["median"] == pytest.approx(truth["Revenue"].median())
    assert result.summary["std"] == pytest.approx(truth["Revenue"].std())


def test_correlation_matches_pandas(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    cols = {"units": "Units", "unit_price": "Unit Price", "revenue": "Revenue"}
    complete = truth[list(cols.values())].dropna()
    for method in ("pearson", "spearman"):
        result = CorrelationOp(columns=list(cols), method=method).run(sales_engine, sales_schema)
        expected = complete.corr(method=method)
        assert len(result.table.rows) == 9
        for a, b, value, n in result.table.rows:
            assert value == pytest.approx(expected.loc[cols[a], cols[b]], abs=1e-6)
            assert n == len(complete)


def test_outliers_iqr_matches_pandas(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    result = OutliersOp(column="revenue", include_columns=["product"], limit=5).run(
        sales_engine, sales_schema
    )
    q1, q3 = truth["Revenue"].quantile([0.25, 0.75])
    upper = q3 + 1.5 * (q3 - q1)
    lower = q1 - 1.5 * (q3 - q1)
    expected = truth[(truth["Revenue"] > upper) | (truth["Revenue"] < lower)]
    assert result.summary["outlier_count"] == len(expected)
    assert result.summary["upper_bound"] == pytest.approx(upper)
    assert [c.name for c in result.table.columns] == ["product", "revenue"]
    assert result.table.rows[0][1] == pytest.approx(expected["Revenue"].max())
    # Only the 5 most extreme are shown, so the summary must give the range of all of them.
    assert result.table.truncated
    assert result.summary["lowest_outlier"] == pytest.approx(expected["Revenue"].min())
    assert result.summary["highest_outlier"] == pytest.approx(expected["Revenue"].max())
    assert result.notes == [
        f"Showing the 5 most extreme of {len(expected)} outliers; lowest_outlier and "
        "highest_outlier cover all of them."
    ]


def test_missing_values(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    result = MissingValuesOp().run(sales_engine, sales_schema)
    rows = {row[0]: row[1] for row in result.table.rows}
    assert rows["discount"] == truth["Discount"].isna().sum()
    assert rows["sales_channel"] == truth["Sales Channel"].isna().sum()
    assert rows["revenue"] == 0


def test_rows_with_contains_filter_escapes_wildcards(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema, truth: pd.DataFrame
) -> None:
    result = RowsOp(
        columns=["order_id", "product", "revenue"],
        filters=[Filter(column="product", op="contains", value="desk")],
        sort_by="revenue",
        limit=3,
    ).run(sales_engine, sales_schema)
    desks = truth[truth["Product"].str.contains("desk", case=False)]
    assert result.summary["matching_rows"] == len(desks)
    assert [row[2] for row in result.table.rows] == list(desks["Revenue"].nlargest(3))
    # A literal % must not act as a wildcard.
    none = RowsOp(filters=[Filter(column="product", op="contains", value="%")]).run(
        sales_engine, sales_schema
    )
    assert none.summary["matching_rows"] == 0


def test_filter_values_are_bound_not_interpolated(
    sales_engine: AnalyticsEngine, sales_schema: DatasetSchema
) -> None:
    hostile = "West' OR '1'='1"
    result = AggregateOp(
        metrics=[Metric(agg="count")], filters=[Filter(column="region", op="eq", value=hostile)]
    ).run(sales_engine, sales_schema)
    assert result.table.rows == [[0]]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"operation": "aggregate", "metrics": [{"agg": "sum", "column": "nope"}]}, "Unknown"),
        ({"operation": "aggregate", "metrics": [{"agg": "sum", "column": "region"}]}, "numeric"),
        (
            {
                "operation": "time_series",
                "date_column": "revenue",
                "grain": "month",
                "metrics": [{"agg": "count"}],
            },
            "datetime",
        ),
        (
            {
                "operation": "aggregate",
                "metrics": [{"agg": "count"}],
                "filters": [{"column": "revenue", "op": "gt", "value": "lots"}],
            },
            "numbers",
        ),
        (
            {
                "operation": "aggregate",
                "metrics": [{"agg": "count"}],
                "filters": [{"column": "region", "op": "gt", "value": "M"}],
            },
            "number or date",
        ),
        (
            {
                "operation": "aggregate",
                "group_by": ['region" ; DROP'],
                "metrics": [{"agg": "count"}],
            },
            "Unknown",
        ),
    ],
)
def test_invalid_operations_raise_clear_errors(
    sales_engine: AnalyticsEngine,
    sales_schema: DatasetSchema,
    payload: dict[str, Any],
    message: str,
) -> None:
    operation = TypeAdapter(AnalysisOperation).validate_python(payload)
    with pytest.raises(OperationError, match=message):
        operation.run(sales_engine, sales_schema)


@pytest.mark.parametrize(
    "payload",
    [
        {"operation": "aggregate", "metrics": []},
        {"operation": "aggregate", "metrics": [{"agg": "sum"}]},
        {"operation": "aggregate", "metrics": [{"agg": "explode", "column": "revenue"}]},
        {"operation": "unknown_op"},
        {"operation": "aggregate", "metrics": [{"agg": "count"}], "limit": 10_000},
        {"operation": "aggregate", "metrics": [{"agg": "count"}], "sql": "DROP TABLE data"},
        {
            "operation": "period_comparison",
            "date_column": "order_date",
            "metric": {"agg": "count"},
            "baseline": {"start": "2024-06-30", "end": "2024-04-01"},
            "current": {"start": "2024-07-01", "end": "2024-09-30"},
        },
    ],
)
def test_schema_rejects_malformed_operations(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(AnalysisOperation).validate_python(payload)


# --- Dates with times, and rows without a category ---------------------------------------------


def _engine_for(csv: str, directory: Path) -> tuple[AnalyticsEngine, DatasetSchema]:
    path, schema = load_dataset(csv_bytes(csv), directory)
    return AnalyticsEngine(path, EngineLimits()), schema


@pytest.fixture(scope="module")
def july(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[AnalyticsEngine, Any]]:
    """One order of 1 at 00:00, 09:30 and 23:59:59 on every day of July 2024."""
    rows = [
        f"2024-07-{day:02d}T{time},1" for day in range(1, 32) for time in ("00:00:00", "09:30:00",
                                                                            "23:59:59")
    ]  # fmt: skip
    engine, schema = _engine_for(
        "\n".join(["ordered_at,amount", *rows]), tmp_path_factory.mktemp("j")
    )
    yield engine, schema
    engine.close()


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("between", ["2024-07-01", "2024-07-31"], 93),
        ("between", ["2024-07-30", "2024-07-31"], 6),
        ("lte", "2024-07-31", 93),
        ("lt", "2024-07-31", 90),
        ("gte", "2024-07-31", 3),
        ("gt", "2024-07-30", 3),
        ("eq", "2024-07-15", 3),
        ("ne", "2024-07-15", 90),
        ("in", ["2024-07-15", "2024-07-16"], 6),
        ("not_in", ["2024-07-15", "2024-07-16"], 87),
        ("lte", "9999-12-31", 93),
        # A value with a time still means that exact moment.
        ("lte", "2024-07-31T09:30:00", 92),
        ("eq", "2024-07-15T09:30:00", 1),
        ("between", ["2024-07-01T09:30:00", "2024-07-01T23:59:59"], 2),
    ],
)
def test_a_date_filter_covers_the_whole_day(
    july: tuple[AnalyticsEngine, DatasetSchema], op: Any, value: Any, expected: int
) -> None:
    engine, schema = july
    result = AggregateOp(
        metrics=[Metric(agg="count")], filters=[Filter(column="ordered_at", op=op, value=value)]
    ).run(engine, schema)
    assert result.table.rows == [[expected]]


@pytest.fixture(scope="module")
def gaps(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[AnalyticsEngine, Any]]:
    """West sells 10, East 20, and rows with no region 1,500."""
    rows = ["2024-01-01,West,10", "2024-01-02,West,0", "2024-01-01,East,20", "2024-01-02,,1500"]
    csv = "\n".join(["day,region,sales", *rows])
    engine, schema = _engine_for(csv, tmp_path_factory.mktemp("g"))
    yield engine, schema
    engine.close()


def test_time_series_split_keeps_rows_with_no_group(
    gaps: tuple[AnalyticsEngine, DatasetSchema],
) -> None:
    engine, schema = gaps
    op = TimeSeriesOp(
        date_column="day",
        grain="month",
        metrics=[Metric(agg="sum", column="sales")],
        group_by="region",
    )
    rows = op.run(engine, schema).table.rows
    assert {row[2]: row[3] for row in rows} == {"West": 10, "East": 20, None: 1500}


@pytest.mark.parametrize(
    ("metric", "expected"),
    [(Metric(agg="sum", column="sales"), {None}), (Metric(agg="count"), {"West"})],
)
def test_time_series_split_ranks_rows_with_no_group_like_any_other(
    gaps: tuple[AnalyticsEngine, DatasetSchema], metric: Metric, expected: set[str | None]
) -> None:
    engine, schema = gaps
    op = TimeSeriesOp(
        date_column="day", grain="month", metrics=[metric], group_by="region", max_groups=1
    )
    assert {row[2] for row in op.run(engine, schema).table.rows} == expected


@pytest.mark.parametrize(("op", "value"), [("ne", "West"), ("not_in", ["West"])])
def test_excluding_a_value_keeps_rows_where_it_is_missing(
    gaps: tuple[AnalyticsEngine, DatasetSchema], op: Any, value: Any
) -> None:
    engine, schema = gaps
    result = AggregateOp(
        metrics=[Metric(agg="sum", column="sales")],
        filters=[Filter(column="region", op=op, value=value)],
    ).run(engine, schema)
    # Everything except West: the total minus West's 10.
    assert result.table.rows == [[1520]]
