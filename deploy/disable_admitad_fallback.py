from pathlib import Path
import sys


env_file = Path(sys.argv[1])
lines = env_file.read_text(encoding="utf-8").splitlines()
desired = {
    "ADMITAD_FALLBACK_COUPONS_PATH": "",
    "ADMITAD_WEBSITE_ID": "3031150",
}
found = {key: False for key in desired}
changed = False

for index, line in enumerate(lines):
    key, separator, value = line.partition("=")
    key = key.strip()
    if separator and key in desired:
        found[key] = True
        if value.strip().strip("\"'") != desired[key]:
            lines[index] = f"{key}={desired[key]}"
            changed = True

for key, value in desired.items():
    if not found[key]:
        lines.append(f"{key}={value}")
        changed = True

if changed:
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("ADMITAD_WEBSITE_ID=3031150; fallback path empty")
else:
    print("ADMITAD_WEBSITE_ID=3031150; fallback already empty")
