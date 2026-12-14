"""Verification tests for DatabaseManager date range methods and EcoHome historical queries."""
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from pprint import pprint
from unittest.mock import MagicMock

# pip install sqlite-vec
from tools import (
    generate_improvement_recommendation,
    query_energy_usage,
    query_solar_generation,
)


def get_reference_dates(db_path: Path):
    """Read date boundaries directly from SQLite independently of tool wrappers."""
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        first_day, last_usage_day = conn.execute(
            "SELECT DATE(MIN(timestamp)), DATE(MAX(timestamp)) FROM energy_usage"
        ).fetchone()
        last_solar_day = conn.execute(
            "SELECT DATE(MAX(timestamp)) FROM solar_generation"
        ).fetchone()[0]

        last_day = min(
            datetime.fromisoformat(first_or_last).date()
            for first_or_last in (last_usage_day, last_solar_day)
        )
        usage_start = (last_day - timedelta(days=2)).isoformat()
        usage_end = (last_day - timedelta(days=1)).isoformat()
        solar_end = last_day.isoformat()
        prior_day = (datetime.fromisoformat(first_day).date() - timedelta(days=2)).isoformat()

        ev_records, ev_kwh = conn.execute(
            """
            SELECT COUNT(*), ROUND(SUM(consumption_kwh), 2)
            FROM energy_usage
            WHERE device_type = 'EV' AND DATE(timestamp) BETWEEN ? AND ?
            """,
            (usage_start, usage_end),
        ).fetchone()

        daily_solar_rows = conn.execute(
            """
            SELECT DATE(timestamp), COUNT(*), ROUND(SUM(generation_kwh), 2)
            FROM solar_generation
            WHERE DATE(timestamp) BETWEEN ? AND ?
            GROUP BY DATE(timestamp)
            ORDER BY DATE(timestamp)
            """,
            (usage_start, solar_end),
        ).fetchall()

    return {
        "usage_start": usage_start,
        "usage_end": usage_end,
        "solar_end": solar_end,
        "prior_day": prior_day,
        "ev_records": ev_records,
        "ev_kwh": ev_kwh or 0.0,
        "daily_solar_rows": daily_solar_rows,
    }


def test_historical_ev(ref):
    result = query_energy_usage.invoke({
        "start_date": ref["usage_start"],
        "end_date": ref["usage_end"],
        "device_type": "EV",
    })
    assert "error" not in result, f"historical_ev failed: {result.get('error')}"
    assert result["total_records"] == ref["ev_records"], (
        f"Expected {ref['ev_records']} EV records, got {result['total_records']}"
    )
    assert abs(result["total_consumption_kwh"] - ref["ev_kwh"]) < 0.01, (
        f"Expected {ref['ev_kwh']} kWh, got {result['total_consumption_kwh']}"
    )
    print(
        f"[PASS] historical_ev ({ref['usage_start']}..{ref['usage_end']}): "
        f"{result['total_records']} records, {result['total_consumption_kwh']} kWh"
    )


def test_daily_solar(ref):
    result = query_solar_generation.invoke({
        "start_date": ref["usage_start"],
        "end_date": ref["solar_end"],
    })
    assert "error" not in result, f"daily_solar failed: {result.get('error')}"
    expected_total_records = sum(row[1] for row in ref["daily_solar_rows"])
    assert result["total_records"] == expected_total_records, (
        f"Expected {expected_total_records} solar records, got {result['total_records']}"
    )
    expected_daily = [
        {"date": day, "total_records": count, "total_generation_kwh": kwh}
        for day, count, kwh in ref["daily_solar_rows"]
    ]
    assert result["daily_generation"] == expected_daily, (
        f"Daily solar mismatch: expected {expected_daily}, got {result['daily_generation']}"
    )
    print(
        f"[PASS] daily_solar ({ref['usage_start']}..{ref['solar_end']}): "
        f"{result['total_records']} records, leaders={result['highest_generation_dates']}"
    )


def test_missing_history(ref):
    result = query_energy_usage.invoke({
        "start_date": ref["prior_day"],
        "end_date": ref["prior_day"],
    })
    assert "error" not in result, f"missing_history failed: {result.get('error')}"
    assert result["total_records"] == 0, (
        f"Expected 0 records for {ref['prior_day']}, got {result['total_records']}"
    )
    print(f"[PASS] missing_history ({ref['prior_day']}): 0 records returned cleanly")


def test_improvement_recommendation(scenario_feedback=None):
    """Verify recommendations are generated only when any score is below 1.0."""
    if scenario_feedback is not None:
        pprint(scenario_feedback)

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.text = (
        "The agent skipped querying energy_data.db before answering. "
        "Update the routing/prompt to query historical usage data before responding."
    )
    mock_client.models.generate_content.return_value = mock_response

    expected_response = {
        "description": "Query energy_data.db and report peak kWh and time."
    }

    failing_test = generate_improvement_recommendation(
        llm_client=mock_client,
        model="gemini-2.5-flash",
        scenario_id="test_failing_scenario",
        user_query="What was my peak energy usage yesterday?",
        actual_response="I don't have that data.",
        tool_calls=[],
        tool_feedback="Missing required database query tool.",
        response_feedback="Did not answer the user's question.",
        scores={"accuracy": 0.0, "completeness": 0.0},
        expected_response=expected_response,
    )

    passing_test = generate_improvement_recommendation(
        llm_client=mock_client,
        model="gemini-2.5-flash",
        scenario_id="test_passing_scenario",
        user_query="What was my peak energy usage yesterday?",
        actual_response="Peak usage was 4.2 kWh at 6:00 PM.",
        tool_calls=["query_energy_db"],
        tool_feedback="Appropriate tool called.",
        response_feedback="Accurate and complete.",
        scores={"accuracy": 1.0, "completeness": 1.0},
        expected_response=expected_response,
    )

    assert failing_test != "", "Expected non-empty LLM recommendation when a score < 1.0"
    assert failing_test != expected_response["description"], (
        "Recommendation should not copy expected_response description verbatim"
    )
    assert passing_test == "", "Expected empty string when all scores == 1.0"
    assert mock_client.models.generate_content.call_count == 1

    print("Failing scenario recommendation:\n", failing_test)
    print("Passing scenario recommendation:", repr(passing_test))
    print("[PASS] improvement_recommendation branches verified")


def main():
    db_path = Path("data/energy_data.db")
    if not db_path.is_file():
        raise FileNotFoundError("data/energy_data.db not found. Run 01_db_setup.ipynb first.")

    ref = get_reference_dates(db_path)
    test_historical_ev(ref)
    test_daily_solar(ref)
    test_missing_history(ref)
    test_improvement_recommendation()
    print("\nAll checks passed!")


if __name__ == "__main__":
    main()