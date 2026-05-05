#!/usr/bin/env python3
"""
Scrape building material prices from Irish retailers.
  - screwfix.ie : BFS over server-rendered HTML (data-qaid selectors)
  - woodies.ie  : Magento 2 GraphQL API (no auth needed)

Stores to SQLite. Works on a-Shell / iOS.
"""

import hashlib
import json
import os
import random
import re
import sqlite3
import time
from collections import deque
from datetime import datetime, timezone
from typing import Deque, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:126.0) Gecko/20100101 Firefox/126.0",
]

DB_PATH = "materials.db"
DELAY = (1.5, 4.0)
MAX_RETRIES = 2
TIMEOUT = 15

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def init_db(path):
    # type: (str) -> sqlite3.Connection
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store TEXT NOT NULL,
            category TEXT,
            name TEXT NOT NULL,
            price_eur REAL NOT NULL,
            url TEXT NOT NULL,
            scraped_at TEXT NOT NULL,
            url_hash TEXT NOT NULL
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_url_hash ON products (url_hash)"
    )
    conn.commit()
    return conn


def insert_product(conn, store, category, name, price, url):
    # type: (sqlite3.Connection, str, str, str, float, str) -> bool
    h = hashlib.md5(url.encode()).hexdigest()
    try:
        conn.execute(
            "INSERT INTO products "
            "(store,category,name,price_eur,url,scraped_at,url_hash) "
            "VALUES (?,?,?,?,?,?,?)",
            (store, category, name, price, url,
             datetime.now(timezone.utc).isoformat(), h),
        )
        return True
    except sqlite3.IntegrityError:
        return False


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

_session = None  # type: Optional[requests.Session]


def sess():
    # type: () -> requests.Session
    global _session
    if _session is None:
        _session = requests.Session()
        _session.headers.update({
            "User-Agent": random.choice(USER_AGENTS),
            "Accept-Language": "en-IE,en;q=0.9",
        })
    return _session


def get_soup(url):
    # type: (str) -> Optional[BeautifulSoup]
    s = sess()
    s.headers["Accept"] = "text/html"
    for attempt in range(1, MAX_RETRIES + 1):
        s.headers["User-Agent"] = random.choice(USER_AGENTS)
        try:
            r = s.get(url, timeout=TIMEOUT)
            r.raise_for_status()
            return BeautifulSoup(r.text, "html.parser")
        except requests.RequestException as e:
            if attempt < MAX_RETRIES:
                time.sleep(random.uniform(*DELAY))
    return None


def gql(endpoint, query, variables=None):
    # type: (str, str, Optional[dict]) -> Optional[dict]
    s = sess()
    s.headers["Content-Type"] = "application/json"
    s.headers["Accept"] = "application/json"
    body = {"query": query}  # type: Dict
    if variables:
        body["variables"] = variables
    for attempt in range(1, MAX_RETRIES + 1):
        s.headers["User-Agent"] = random.choice(USER_AGENTS)
        try:
            r = s.post(endpoint, json=body, timeout=TIMEOUT)
            r.raise_for_status()
            return r.json()
        except requests.RequestException:
            if attempt < MAX_RETRIES:
                time.sleep(random.uniform(*DELAY))
    return None


def robots_ok(base, target):
    # type: (str, str) -> bool
    s = sess()
    rp = RobotFileParser()
    rp.set_url(base + "/robots.txt")
    try:
        r = s.get(base + "/robots.txt", timeout=10)
        if r.status_code == 200:
            rp.parse(r.text.splitlines())
        else:
            return True
    except requests.RequestException:
        return True
    return rp.can_fetch("*", target)


# ===================================================================
# WOODIES.IE  (Magento 2 GraphQL)
# ===================================================================

WOODIES_GQL = "https://www.woodies.ie/graphql"
WOODIES_BASE = "https://www.woodies.ie"

# Top-level category IDs to crawl (with all children).
# Covers: DIY & Building, Paint, Bathroom & Plumbing, Heating,
#         Lighting, Outdoor Living, Lawn & Garden, Homewares.
WOODIES_ROOT_IDS = [
    2034,  # DIY & Building Materials
    2124,  # Paint & Decorating
    1282,  # Bathroom & Plumbing
    1824,  # Home Heating & Solid Fuels
    2114,  # Lighting & Lightbulbs
    2267,  # Lawn & Garden Centre
    2287,  # Outdoor Living
    2080,  # Homewares & Furniture
]

WOODIES_CATEGORY_QUERY = """
query ($ids: [String!]) {
  categoryList(filters: { ids: { in: $ids } }) {
    id name
    children {
      id name url_path product_count
      children {
        id name url_path product_count
      }
    }
  }
}
"""

WOODIES_PRODUCTS_QUERY = """
query ($catId: String!, $page: Int!, $size: Int!) {
  products(
    filter: { category_id: { eq: $catId } }
    pageSize: $size
    currentPage: $page
  ) {
    total_count
    items {
      name
      sku
      url_key
      price_range {
        minimum_price {
          final_price { value currency }
        }
      }
    }
    page_info { current_page total_pages }
  }
}
"""


def woodies_get_leaf_cats():
    # type: () -> List[Tuple[int, str]]
    """Fetch category tree, return leaf categories (id, name)."""
    ids = [str(i) for i in WOODIES_ROOT_IDS]
    data = gql(WOODIES_GQL, WOODIES_CATEGORY_QUERY, {"ids": ids})
    if not data or "data" not in data:
        return []

    leaves = []
    for root in data["data"].get("categoryList", []):
        for child in root.get("children", []):
            subs = child.get("children", [])
            if subs:
                for sub in subs:
                    cnt = sub.get("product_count", 0)
                    if cnt and cnt > 0:
                        leaves.append((sub["id"], sub["name"]))
            else:
                cnt = child.get("product_count", 0)
                if cnt and cnt > 0:
                    leaves.append((child["id"], child["name"]))
    return leaves


def scrape_woodies(conn):
    # type: (sqlite3.Connection) -> Tuple[int, int, int]
    print("\n" + "=" * 60)
    print("WOODIES.IE (GraphQL)")
    print("=" * 60)

    leaves = woodies_get_leaf_cats()
    print("{} leaf categories found.\n".format(len(leaves)))

    total_ins = 0
    total_skip = 0
    cat_count = 0
    page_size = 50

    for cat_id, cat_name in leaves:
        page = 1
        cat_ins = 0
        cat_skip = 0
        total_pages = 1

        while page <= total_pages:
            time.sleep(random.uniform(0.5, 1.5))
            data = gql(WOODIES_GQL, WOODIES_PRODUCTS_QUERY,
                       {"catId": str(cat_id), "page": page, "size": page_size})
            if not data or "data" not in data:
                break

            prods = data["data"]["products"]
            items = prods.get("items", [])
            if not items:
                break

            pi = prods.get("page_info", {})
            total_pages = pi.get("total_pages", 1)

            for item in items:
                pr = item.get("price_range", {})
                mp = pr.get("minimum_price", {})
                fp = mp.get("final_price", {})
                price = fp.get("value", 0)
                if not price or price <= 0:
                    continue
                url_key = item.get("url_key", item.get("sku", ""))
                url = "{}/{}-{}".format(WOODIES_BASE, url_key, item.get("sku", ""))
                name = item.get("name", "")
                if insert_product(conn, "woodies", cat_name, name, price, url):
                    cat_ins += 1
                else:
                    cat_skip += 1

            conn.commit()
            page += 1

        if cat_ins or cat_skip:
            cat_count += 1
            total_ins += cat_ins
            total_skip += cat_skip
            print("[{}] {} -> +{} new, {} dup".format(
                cat_count, cat_name, cat_ins, cat_skip))

    return cat_count, total_ins, total_skip


# ===================================================================
# SCREWFIX.IE  (HTML BFS)
# ===================================================================

SCREWFIX_BASE = "https://www.screwfix.ie"

SCREWFIX_SEEDS = [
    "/c/building-flooring/cat850188",
    "/c/screws-nails-fixings/cat840002",
    "/c/sealants-adhesives/cat850030",
    "/c/heating-plumbing/cat830950",
    "/c/bathrooms-kitchens/cat810412",
    "/c/electrical-lighting/cat840780",
    "/c/decorating/cat850130",
    "/c/security-ironmongery/cat4190012",
    "/c/safety-workwear/cat850322",
    "/c/tools/cat830034",
    "/c/storage-ladders/cat831422",
    "/c/outdoor-gardening/cat840458",
]


def sf_extract(soup):
    # type: (BeautifulSoup) -> List[dict]
    h = soup.select_one('[data-qaid="h1-seo-heading"]')
    cat = h.get_text(strip=True) if h else "Unknown"
    out = []
    for card in soup.select('[data-qaid="product-card"]'):
        a = card.select_one('[data-qaid="product_description"]')
        p = card.select_one('[data-qaid="price"]')
        if not a or not p:
            continue
        name = re.sub(r"\s*\(\w+\)\s*$", "", a.get_text(strip=True))
        href = a.get("href", "")
        if not href:
            continue
        m = re.search(r"[\d]+\.[\d]{2}", p.get_text(strip=True).replace(",", "."))
        if not m:
            continue
        v = float(m.group())
        if v > 0:
            out.append({"name": name, "price": v,
                        "url": urljoin(SCREWFIX_BASE, href), "category": cat})
    return out


def sf_children(soup, dept_prefix):
    # type: (BeautifulSoup, str) -> List[str]
    out = []
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        if href.startswith(dept_prefix) and "/cat" in href:
            out.append(SCREWFIX_BASE + href)
    return out


def sf_next(soup):
    # type: (BeautifulSoup) -> Optional[str]
    btn = soup.select_one('[data-qaid="pagination-button-next"]')
    if btn and btn.get("href"):
        return urljoin(SCREWFIX_BASE, btn["href"])
    return None


def scrape_screwfix(conn):
    # type: (sqlite3.Connection) -> Tuple[int, int, int]
    print("\n" + "=" * 60)
    print("SCREWFIX.IE (HTML BFS)")
    print("=" * 60)

    if not robots_ok(SCREWFIX_BASE, SCREWFIX_BASE + SCREWFIX_SEEDS[0]):
        print("BLOCKED by robots.txt")
        return 0, 0, 0

    visited = set()  # type: Set[str]
    queue = deque()  # type: Deque[Tuple[str, str]]
    for path in SCREWFIX_SEEDS:
        url = SCREWFIX_BASE + path
        dept = "/".join(path.split("/")[:3])
        if url not in visited:
            visited.add(url)
            queue.append((url, dept))

    total_ins = 0
    total_skip = 0
    cat_count = 0

    while queue:
        url, dept = queue.popleft()
        time.sleep(random.uniform(*DELAY))
        soup = get_soup(url)
        if soup is None:
            continue

        products = sf_extract(soup)
        if products:
            cat_count += 1
            cat_name = products[0]["category"]
            ins = 0
            skip = 0

            for p in products:
                if insert_product(conn, "screwfix", p["category"],
                                  p["name"], p["price"], p["url"]):
                    ins += 1
                else:
                    skip += 1
            conn.commit()

            nurl = sf_next(soup)
            pg = 1
            while nurl and pg < 50:
                pg += 1
                time.sleep(random.uniform(*DELAY))
                s2 = get_soup(nurl)
                if s2 is None:
                    break
                p2 = sf_extract(s2)
                if not p2:
                    break
                for p in p2:
                    if insert_product(conn, "screwfix", p["category"],
                                      p["name"], p["price"], p["url"]):
                        ins += 1
                    else:
                        skip += 1
                conn.commit()
                nurl = sf_next(s2)

            total_ins += ins
            total_skip += skip
            print("[{}] {} -> +{} new, {} dup ({} pg)".format(
                cat_count, cat_name, ins, skip, pg))
        else:
            children = sf_children(soup, dept)
            added = 0
            for c in children:
                if c not in visited:
                    visited.add(c)
                    queue.append((c, dept))
                    added += 1
            h = soup.select_one('[data-qaid="h1-seo-heading"]')
            if h and added:
                print("  hub: {} (+{})".format(h.get_text(strip=True), added))

    return cat_count, total_ins, total_skip


# ===================================================================
# Main
# ===================================================================

def main():
    conn = init_db(DB_PATH)
    print("DB: {}\n".format(DB_PATH))

    w_cats, w_ins, w_skip = scrape_woodies(conn)
    s_cats, s_ins, s_skip = scrape_screwfix(conn)

    total = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]

    # Per-store summary
    for store in ("woodies", "screwfix"):
        cnt = conn.execute(
            "SELECT COUNT(*) FROM products WHERE store=?", (store,)
        ).fetchone()[0]
        print("\n  {}: {} products".format(store, cnt))

    conn.close()
    print("\n" + "=" * 60)
    print("Done. {} total products in DB.".format(total))
    print("  woodies : {} cats, +{} new, {} dup".format(w_cats, w_ins, w_skip))
    print("  screwfix: {} cats, +{} new, {} dup".format(s_cats, s_ins, s_skip))


if __name__ == "__main__":
    main()
