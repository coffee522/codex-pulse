import json
import sys
import time

mode = sys.argv[1]
initialized = False
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialized":
        initialized = True
        continue
    if "id" not in request:
        continue
    if method == "initialize":
        assert request["params"]["clientInfo"]["name"] == "codexpulse"
        result = {"userAgent": "test"}
    else:
        assert initialized
        if mode == "timeout":
            time.sleep(30)
        if mode == "eof":
            break
        if mode == "malformed":
            print("invalid JSON", flush=True)
            break
        if mode == "error":
            print(json.dumps({"id": request["id"], "error": {"code": -32000, "message": "private-test-value"}}),
                  flush=True)
            continue
        result = {"account": None} if method == "account/read" else {"rateLimits": {}}
    for message in (
        {"method": "account/rateLimits/updated", "params": {"private": "private-test-value"}},
        {"id": -999, "result": {}},
        {"id": request["id"], "result": result},
    ):
        print(json.dumps(message), flush=True)
