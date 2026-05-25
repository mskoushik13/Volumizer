import os
import requests
from configparser import ConfigParser

CONFIG = ConfigParser()

# ✅ Go from utils/ → project root
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "configvolNew.ini")

print("CONFIG PATH:", CONFIG_PATH)

CONFIG.read(CONFIG_PATH)

INSERT_UPDATE_URL = CONFIG.get("url_db", "insertUpdate", fallback=None)
EVENT_STATUS_URL = CONFIG.get("url_db", "EventStatus", fallback=None)
LOAD_MONITOR_URL = CONFIG.get("url_db", "LoadMonitor", fallback=None)

print("INSERT_UPDATE_URL:", INSERT_UPDATE_URL)
print("EVENT_STATUS_URL:", EVENT_STATUS_URL)
print("LOAD_MONITOR_URL:", LOAD_MONITOR_URL)

def safe_post(url, payload, api_name="UNKNOWN"):
    try:
        if not url:
            print("\n==============================")
            print(f"API NAME     : {api_name}")
            print("URL not configured in config file.")
            print("==============================\n")
            return None

        response = requests.post(
            url,
            json=payload,
            verify=False,
            timeout=30
        )

        print("\n==============================")
        print(f"API NAME     : {api_name}")
        print(f"URL          : {url}")
        print(f"Payload      : {payload}")
        print(f"Status Code  : {response.status_code}")
        try:
            print(f"Response JSON: {response.json()}")
        except Exception:
            print(f"Response Text: {response.text}")
        print("==============================\n")

        return response

    except Exception as e:
        print("\n==============================")
        print(f"API NAME     : {api_name}")
        print(f"ERROR        : {str(e)}")
        print("==============================\n")
        return None


def call_insert_update(request_id, status_id, table_id, message):
    payload = {
        "RequestId": request_id,
        "StatusId": status_id,
        "TableId": int(table_id) if table_id is not None else None,
        "Message": message
    }
    return safe_post(INSERT_UPDATE_URL, payload, api_name="InsertUpdate")


def call_event_status(request_id, status_id):
    payload = {
        "RequestId": request_id,
        "StatusId": status_id
    }
    return safe_post(EVENT_STATUS_URL, payload, api_name="EventStatus")


def call_load_monitor(request_id, total_tables, completed, aborted):
    payload = {
        "RequestId": request_id,
        "TotalTables": total_tables,
        "Completed": completed,
        "Aborted": aborted
    }
    return safe_post(LOAD_MONITOR_URL, payload, api_name="LoadMonitor")