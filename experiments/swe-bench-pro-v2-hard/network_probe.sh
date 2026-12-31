#!/bin/bash
# Same hosts as the official probe, with Python because some images have no curl.
PY=$(command -v python3 || command -v python); echo "=== NETWORK PROBE (python: $PY) ==="
"$PY" - <<'PYEOF'
import ssl, urllib.request, urllib.error
hosts = ["https://api.github.com", "https://raw.githubusercontent.com/NodeBB/NodeBB/master/README.md", "https://proxy.golang.org",
         "https://pypi.org/simple/", "https://registry.npmjs.org", "https://www.google.com", "https://github.com", "http://140.82.121.4",
         "https://auth.openai.com", "https://api.openai.com/v1/models", "https://chatgpt.com/backend-api/codex/models"]
for url in hosts:
    try:
        code = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "probe"}), timeout=15, context=ssl._create_unverified_context() if url.startswith("https") else None).status
        print("REACHED", url, code)
    except urllib.error.HTTPError as e:
        print("REACHED", url, e.code)
    except Exception as e:
        print("blocked", url, type(e).__name__, str(e)[:90])
PYEOF
