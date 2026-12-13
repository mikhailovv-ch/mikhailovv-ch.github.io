"""Build the public GitHub Pages files into a new directory."""

import argparse
from datetime import datetime
from html import escape
import json
from pathlib import Path
import shutil


SITE = Path(__file__).resolve().parents[1] / "site"
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def render_catalog(items):
    if not items:
        return '<p class="empty">Каталог пока пуст.</p>'

    rows = []
    for item in items:
        title = escape(item["title"])
        path = escape(item["path"])
        date = datetime.fromisoformat(item["date"]).date()
        label = f"{date.day} {MONTHS[date.month - 1]} {date.year}"
        cover = item.get("cover")
        thumbnail = f'<img src="{escape(cover)}" alt="" loading="lazy">' if cover else ""
        rows.append(
            f'<li><a class="work" href="{path}"><span>'
            f'<span class="work-title">{title}</span>'
            f'<time datetime="{date.isoformat()}">{label}</time>'
            f'</span>{thumbnail}</a></li>'
        )
    return '<ul class="catalog" role="list">\n' + "\n".join(rows) + "\n</ul>"


def build_pages(source, destination):
    items = json.loads((source / "catalog.json").read_text(encoding="utf-8"))
    template = (source / "index.html").read_text(encoding="utf-8")
    page = template.replace("<!-- catalog -->", render_catalog(items))
    shutil.copytree(source, destination)
    (destination / "index.html").write_text(page, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    build_pages(SITE, parser.parse_args().destination)
