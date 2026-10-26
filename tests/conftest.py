"""Тести працюють у тимчасовому каталозі даних: справжню базу meter_minder.db не чіпають."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="mm_test_")   # до імпорту store/server
os.environ["TUYA_SOURCE"] = "ha"
os.environ["HA_TOKEN"] = "t" * 40          # не використовується: Home Assistant у тестах підмінено
os.environ["LIGHTING_API_KEY"] = "k" * 40
