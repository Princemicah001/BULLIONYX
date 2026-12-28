from datetime import datetime, timezone

from gie.trading.news_guard import _high_impact_bls_schedule_events


def test_bls_yearly_schedule_parser_extracts_high_impact_releases():
    html = """
    <html><body>
      <h1>January 2027</h1>
      <table>
        <tr><td>Friday, January 08, 2027</td><td>08:30 AM</td>
            <td>Employment Situation for December 2026</td></tr>
        <tr><td>Tuesday, January 05, 2027</td><td>10:00 AM</td>
            <td>Job Openings and Labor Turnover Survey for November 2026</td></tr>
        <tr><td>Wednesday, January 13, 2027</td><td>08:30 AM</td>
            <td>Consumer Price Index for December 2026</td></tr>
        <tr><td>Thursday, January 14, 2027</td><td>08:30 AM</td>
            <td>Producer Price Index for December 2026</td></tr>
        <tr><td>Friday, January 01, 2027</td><td></td>
            <td>New Year's Day</td></tr>
      </table>
      NOTE: All times on calendar are Eastern Time.
      Last Modified Date: November 09, 2026
    </body></html>
    """
    source_url = "https://www.bls.gov/schedule/2027/home.htm"

    events = _high_impact_bls_schedule_events(html, source_url)

    assert [event["title"] for event in events] == [
        "Employment Situation for December 2026",
        "Consumer Price Index for December 2026",
        "Producer Price Index for December 2026",
    ]
    assert events[0]["event_at"] == "2027-01-08T13:30:00+00:00"
    assert events[1]["event_at"] == "2027-01-13T13:30:00+00:00"
    assert all(event["provider"] == "BLS" for event in events)
    assert all(event["source_url"] == source_url for event in events)
    assert all(event["impact"] == "high" for event in events)


def test_bls_yearly_schedule_parser_applies_daylight_saving_time():
    html = """
    <html><body>
      Friday, July 02, 2027 08:30 AM Employment Situation for June 2027
      NOTE: All times on calendar are Eastern Time.
    </body></html>
    """

    events = _high_impact_bls_schedule_events(
        html, "https://www.bls.gov/schedule/2027/home.htm"
    )

    assert len(events) == 1
    assert events[0]["event_at"] == "2027-07-02T12:30:00+00:00"
