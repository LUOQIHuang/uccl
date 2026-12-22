"""Small service acceptance test. Run only against the diagnostic API on node3."""
import json
from urllib.request import build_opener, ProxyHandler, Request

client = build_opener(ProxyHandler({}))
base = "http://127.0.0.1:28100"
with client.open(base + "/health", timeout=10) as response:
    if response.status != 200:
        raise RuntimeError("API not ready")
payload = json.dumps(dict(model="qwen15-uccl-test",
                          messages=[dict(role="user", content="What is 17 + 25? Reply with just the number.")],
                          temperature=0, max_tokens=16)).encode()
outputs = []
for _ in range(2):
    req = Request(base + "/v1/chat/completions", data=payload,
                  headers={"Content-Type": "application/json"})
    with client.open(req, timeout=180) as response:
        outputs.append(json.load(response)["choices"][0]["message"]["content"].strip())
ok = outputs == ["42", "42"]
print(json.dumps(dict(replies=outputs, exact_42=ok)))
if not ok:
    raise SystemExit("Inspect replies. A formatting difference is not evidence of data corruption.")
