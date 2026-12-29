"""把 docs/manual/index.html 转成 docs/使用说明.md（在 GitHub 上看用）。改了网页版以后跑一次：python tools\\manual_md.py"""

from __future__ import annotations

import html
import re
from pathlib import Path

DOCS = Path(__file__).resolve().parents[1] / "docs"


def convert(src: str) -> str:
    s = src[src.index("<main>") + 6 : src.index("</main>")]
    s = re.sub(r"<pre><code>([\s\S]*?)</code></pre>", lambda m: "\n\n```\n" + m[1] + "\n```\n\n", s)
    s = re.sub(r'<img[^>]*?src="([^"]+)"[^>]*?alt="([^"]*)"[^>]*>', r"\n\n![\2](manual/\1)\n\n", s)
    s = re.sub(r'<h2 id="(\w+)">([\s\S]*?)</h2>', r'\n\n<a id="\1"></a>\n\n## \2\n\n', s)
    s = re.sub(r"<h1>([\s\S]*?)</h1>", r"# \1\n\n", s)
    s = re.sub(r"<h3>([\s\S]*?)</h3>", r"\n\n### \1\n\n", s)

    def table(m):
        rows = [[re.sub(r"\s+", " ", c).strip() for c in re.findall(r"<t[hd]>([\s\S]*?)</t[hd]>", r)] for r in re.findall(r"<tr>([\s\S]*?)</tr>", m[0])]
        return "\n\n" + "\n".join("| " + " | ".join(r) + " |" + ("\n|" + " --- |" * len(r) if i == 0 else "") for i, r in enumerate(rows)) + "\n\n"

    s = re.sub(r"<table>[\s\S]*?</table>", table, s)
    s = re.sub(r"<ol>([\s\S]*?)</ol>", lambda m: "\n\n" + "\n".join(f"{i}. {x.strip()}" for i, x in enumerate(re.findall(r"<li>([\s\S]*?)</li>", m[1]), 1)) + "\n\n", s)
    s = re.sub(r"<ul>([\s\S]*?)</ul>", lambda m: "\n\n" + "\n".join(f"- {x.strip()}" for x in re.findall(r"<li>([\s\S]*?)</li>", m[1])) + "\n\n", s)
    s = re.sub(r'<div class="tip">([\s\S]*?)</div>', r"\n\n> \1\n\n", s)
    s = re.sub(r"<p[^>]*>([\s\S]*?)</p>", r"\n\n\1\n\n", s)
    s = re.sub(r"</?b>", "**", s)
    s = re.sub(r"<code>([\s\S]*?)</code>", r"`\1`", s)
    s = re.sub(r'<a href="([^"]+)">([\s\S]*?)</a>', r"[\2](\1)", s)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(s)).strip() + "\n"


if __name__ == "__main__":
    (DOCS / "使用说明.md").write_text(convert((DOCS / "manual" / "index.html").read_text(encoding="utf-8")), encoding="utf-8")
