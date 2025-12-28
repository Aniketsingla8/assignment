import json, logging, uuid, time
from datetime import datetime

def log_request(**kwargs):
    record = {
        "ts": datetime.utcnow().isoformat() + "Z",
        **kwargs
    }
    print(json.dumps(record))
