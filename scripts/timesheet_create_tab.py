"""Create one year's timesheet tab (and `_agent`) in a spreadsheet, by hand — for proving the
layout on a COPY of the spreadsheet before the controller is allowed near the real one.

It does exactly what the controller does when a tab is missing, through the same code
(`timesheet.create_tabs`): one request per tab, then a read-back that checks the dates came
back as dates and the formulas computed. It asks nobody and mails nothing. A tab that already
exists is reported and left alone.

    GOOGLE_SHEETS_SA_JSON=...  CLEANING_SPREADSHEET_ID=<the COPY's id> \\
        uv run python scripts/timesheet_create_tab.py 2027            # says what it would do
        uv run python scripts/timesheet_create_tab.py 2027 --create   # does it

The spreadsheet is whichever one CLEANING_SPREADSHEET_ID names. Point it at the copy.
"""

from __future__ import annotations

import argparse
import datetime
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from reconciler import timesheet  # noqa: E402
from reconciler import timesheet_layout as layout  # noqa: E402
from reconciler.adapters.sheets import ENV_KEY, ENV_SPREADSHEET, GoogleSheets  # noqa: E402
from reconciler.agent_tools.cleaning_timesheet import DEFAULT_OBJECT, load_spec  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("year", type=int)
    parser.add_argument("--create", action="store_true",
                        help="create what is missing (default: only say what would be created)")
    parser.add_argument("--object", type=pathlib.Path, default=DEFAULT_OBJECT,
                        help="the CleaningTimesheet object to take workDays and tabPattern from")
    options = parser.parse_args(argv)

    spec = load_spec(options.object)
    sheet = GoogleSheets.from_env(os.environ)
    if sheet is None:
        print(f"{ENV_KEY} and {ENV_SPREADSHEET} must both be set", file=sys.stderr)
        return 2

    wanted = {spec.tab_for(options.year): options.year, timesheet.AGENT_TAB: None}
    missing = {}
    for tab, year in wanted.items():
        try:
            rows = sheet.values(tab)
            print(f"tab {tab!r} exists ({len(rows)} rows) — left exactly as it is")
        except timesheet.MissingTab:
            missing[tab] = year
            print(f"tab {tab!r} does not exist — {'creating' if options.create else 'would create'}")
    if not missing or not options.create:
        return 0

    now = datetime.datetime.now(datetime.UTC)
    plan = timesheet.Plan(timesheet=spec.name, now=now, window_start=now.date(),
                          today=now.date(), expected=[], create=missing)
    try:
        created = timesheet.create_tabs(plan, spec, sheet)
    except timesheet.SheetError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"created and read back as written: {', '.join(created)}")

    tab = spec.tab_for(options.year)
    if tab in created:
        print(f"\n{tab!r} as the spreadsheet DISPLAYS it (first rows, and the Total row):")
        shown = sheet.values(tab, formatted=True)
        for index in (0, 1, 2, 3, 12, 13):
            if index < len(shown):
                row = shown[index] + [""] * (len(layout.COLUMNS) - len(shown[index]))
                print("  " + " | ".join(f"{str(v):<14}" for v in row[:len(layout.COLUMNS)]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
