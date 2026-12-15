"""Print the CHANGELOG section for a version tag (used by the release workflow)."""
import re
import sys

tag = sys.argv[1].lstrip("v")
text = open("CHANGELOG.md", encoding="utf-8").read()
m = re.search(rf"^## {re.escape(tag)}\b.*?$(.*?)(?=^## |\Z)", text, re.S | re.M)
body = m.group(1).strip() if m else "See CHANGELOG.md."
print(body + "\n\nDownload the zip below, unzip it, and follow the setup steps in the README.")
