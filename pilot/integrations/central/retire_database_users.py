import sys
from pathlib import Path

from pilot.core.bench import Bench

if __name__ == "__main__":
    for site in Bench(Path(sys.argv[1])).sites():
        site.retire_database_user()
