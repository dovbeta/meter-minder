"""List Tuya devices linked to the cloud project and print their current readings."""
import json
import os
import sys

import tinytuya
from dotenv import load_dotenv

load_dotenv()

cloud = tinytuya.Cloud(
    apiRegion=os.getenv("TUYA_REGION", "eu"),
    apiKey=os.getenv("TUYA_ACCESS_ID"),
    apiSecret=os.getenv("TUYA_ACCESS_SECRET"),
)
if cloud.error:
    sys.exit(f"Tuya auth error: {cloud.error}")

devices = cloud.getdevices(verbose=False)
if not isinstance(devices, list):
    sys.exit(f"getdevices failed: {devices}")

# Keep the full list (incl. local_key) for later local polling; .gitignore'd.
with open("devices.json", "w", encoding="utf-8") as f:
    json.dump(devices, f, ensure_ascii=False, indent=2)


def scales(dev_id):
    """Map status code -> decimal scale from the device's specification."""
    spec = cloud.cloudrequest(f"/v1.0/iot-03/devices/{dev_id}/specification")
    out = {}
    for item in (spec.get("result") or {}).get("status", []):
        try:
            out[item["code"]] = json.loads(item["values"]).get("scale", 0)
        except (ValueError, KeyError, TypeError):
            pass
    return out


print(f"Devices: {len(devices)}\n")
for d in devices:
    print(f"== {d.get('name')}  [{d.get('category')}] {d.get('product_name', '')}")
    print(f"   id={d.get('id')}  online={d.get('online')}")
    status = cloud.getstatus(d["id"])
    if not status.get("success"):
        print(f"   status error: {status.get('msg')}\n")
        continue
    sc = scales(d["id"])
    for s in status["result"]:
        v, k = s["value"], sc.get(s["code"], 0)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and k:
            v = v / 10**k
        print(f"   {s['code']:<28} {v}")
    print()
