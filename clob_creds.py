from pathlib import Path
from py_clob_client.client import ClobClient

p = Path(".env")
lines = p.read_text(encoding="utf-8").splitlines()
env = {}
for line in lines:
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
pk = env.get("POLYMARKET_PRIVATE_KEY", "")
if not pk:
    raise SystemExit("POLYMARKET_PRIVATE_KEY is empty in .env")
c = ClobClient("https://clob.polymarket.com", chain_id=137, key=pk).create_or_derive_api_creds()
new = {
    "POLYMARKET_CLOB_API_KEY": c.api_key,
    "POLYMARKET_CLOB_SECRET": c.api_secret,
    "POLYMARKET_CLOB_PASSPHRASE": c.api_passphrase,
}
out = []
for line in lines:
    k = line.split("=", 1)[0].strip()
    out.append(f"{k}={new.pop(k)}" if k in new else line)
out += [f"{k}={v}" for k, v in new.items()]
p.write_text("\n".join(out) + "\n", encoding="utf-8")
print("Saved CLOB API key, secret and passphrase to .env (values not shown).")