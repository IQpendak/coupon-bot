from pathlib import Path
import sys


env_file = Path(sys.argv[1])
lines = env_file.read_text(encoding="utf-8").splitlines()
changed = False
found = False

for index, line in enumerate(lines):
    key, separator, value = line.partition("=")
    if separator and key.strip() == "ADMITAD_FALLBACK_COUPONS_PATH":
        found = True
        if value.strip().strip("\"'") != "":
            lines[index] = f"{key}="
            changed = True

if not found:
    lines.append("ADMITAD_FALLBACK_COUPONS_PATH=")
    changed = True

if changed:
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("ADMITAD_FALLBACK_COUPONS_PATH cleared")
else:
    print("ADMITAD_FALLBACK_COUPONS_PATH already empty")
