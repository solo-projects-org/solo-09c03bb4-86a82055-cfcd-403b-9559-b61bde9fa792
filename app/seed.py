"""Fixed customer/feeder roster used to seed the database.

Each customer has one or two feeders; power stays on as long as *any* feeder
is energized.  This is the canonical seed for the Docker demo and tests.
"""

ROSTER: dict[str, list[str]] = {
    "C1001": ["F1", "F2"],
    "C1002": ["F2", "F3"],
    "C1003": ["F3"],
}
