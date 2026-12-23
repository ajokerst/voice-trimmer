import os
import sys
import tempfile
from pathlib import Path

# main.py creates its folders at import time, so point it somewhere throwaway.
os.environ["DATA_ROOT"] = tempfile.mkdtemp(prefix="vt-test-")
os.environ["AUDIO_CHECK"] = "off"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
