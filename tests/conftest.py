import os
import sys
from pathlib import Path

# Keep test runs out of Application Insights. load_dotenv() does not override a variable
# that is already set, so the empty value wins over the key in .env.
os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] = ""

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Part H writes a SQLite log; keep test runs out of the real one.
import tempfile as _tempfile
os.environ["CONFIDENCE_DB_PATH"] = os.path.join(_tempfile.mkdtemp(), "confidence.db")
