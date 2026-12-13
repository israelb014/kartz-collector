#!/usr/bin/env python3
"""Shared fetch/parse layer for the price-transparency ETL.

One module, five portals, N chains. Everything chain-specific lives in
stores.json; everything portal-specific lives in a Portal subclass below.
Adding a chain that uses an existing portal = a stores.json entry, no code.
"""
import gzip, html, io, json, os, re, sys, zipfile
from urllib.parse import urljoin
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import requests, urllib3
urllib3.disable_warnings()

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
KINDS = ("price", "promo", "stores")

# (connect, read). A portal that is simply not there must cost seconds, not a
# minute — discovery probes several dead candidates per chain.
T_LIST = (8, 45)      # listings / logins
T_FILE = (8, 240)     # file downloads, which are genuinely large


class PortalError(RuntimeError):
    """Anything that makes a chain unusable for this run."""


# ---------------------------------------------------------------- archives
def unwrap(raw):
    """gz / zip / plain -> XML bytes. Multi-entry zips: pick an entry that
    actually looks like price XML instead of trusting namelist()[0]."""
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if raw[:2] == b"PK":
        zf = zipfile.ZipFile(io.BytesIO(raw))
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise PortalError("empty zip archive")
        scored = []
        for n in names:
            try:
                body = zf.read(n)
            except Exception:
                continue
            head = body[:4096].lstrip()
            if not head.startswith(b"<") and b"<" not in body[:64]:
                continue
            probe = body[:20000].lower()
            score = sum(2 for t in (b"<item", b"<promotion", b"<store") if t in probe)
            score += 1 if n.lower().endswith(".xml") else 0
            scored.append((score, len(body), n, body))
        if not scored:
            raise PortalError(f"no XML-looking entry in zip: {names[:5]}")
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return scored[0][3]
    return raw


def parse_xml(raw):
    data = unwrap(raw)
    start = data.find(b"<")
    if start < 0:
        raise PortalError("payload contains no XML")
    return ET.fromstring(data[start:])


# ---------------------------------------------------------------- XML -> rows
def cmap(el):
    return {c.tag.lower().split("}")[-1]: (c.text or "").strip() for c in el}


def items_of(root):
    """Every element carrying an itemcode + a price becomes a product row."""
    out = {}
    for el in root.iter():
        m = cmap(el)
        if "itemcode" in m and ("itemprice" in m or "unitofmeasureprice" in m):
            code = m.get("itemcode", "").strip()
            if not code:
                continue
            try:
                price = float(m.get("itemprice") or m.get("unitofmeasureprice") or 0)
            except ValueError:
                continue
            name = (m.get("itemname") or m.get("itemnm") or "").strip()
            if not name or price <= 0:
                continue
            try:
                status = int(m.get("itemstatus") or 1)
            except ValueError:
                status = 1
            out[code] = {"barcode": code, "name": name, "price": price, "status": status,
                         "manufacturer": (m.get("manufacturername") or m.get("manufacturer") or "").strip(),
                         "qty": (m.get("quantity") or "").strip(),
                         "unit": (m.get("unitqty") or "").strip()}
    return list(out.values())


def txt(el, *names):
    for c in el.iter():
        if c.tag.lower().split("}")[-1] in names:
            return (c.text or "").strip()
    return ""


def parse_dt(s):
    s = (s or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            pass
    return None


def promos_of(root):
    out = []
    for el in root.iter():
        if el.tag.lower().split("}")[-1] not in ("promotion", "promo", "sale"):
            continue
        pid = txt(el, "promotionid", "promoid")
        desc = txt(el, "promotiondescription", "promodescription", "description")
        if not pid or not desc:
            continue
        end = parse_dt(txt(el, "promotionenddate", "enddate"))
        if end and end < datetime.now() - timedelta(hours=12):
            continue
        price = txt(el, "discountedprice", "discountprice", "promotionprice")
        try:
            price = float(price) if price else None
        except ValueError:
            price = None
        barcodes = set()
        for it in el.iter():
            if it.tag.lower().split("}")[-1] == "itemcode" and it.text:
                barcodes.add(it.text.strip())
        remark = txt(el, "remark", "remarks", "clubs", "additionalrestrictions")
        out.append({"promo_id": pid, "desc": desc[:300], "price": price,
                    "min_qty": txt(el, "minqty", "minquantity") or None,
                    "start": parse_dt(txt(el, "promotionstartdate", "startdate")),
                    "end": end, "remark": remark[:200] if remark else None,
                    "barcodes": list(barcodes)[:500]})
    return out


def describe_xml(root, limit=10):
    """Tag census of a parsed file — what to print when a parser finds nothing."""
    from collections import Counter
    tags = Counter(el.tag.lower().split("}")[-1] for el in root.iter())
    return (f"root=<{root.tag.split('}')[-1]}> tags: "
            + ", ".join(f"{t}x{n}" for t, n in tags.most_common(limit)))


def chain_identity(root):
    """(ChainId, ChainName) as published inside a file — used to prove that a
    guessed tenant/chain_id really is the chain we think it is."""
    return txt(root, "chainid"), txt(root, "chainname", "chainnm")


def stores_of(root):
    """StoresFull -> [{store_id, name, city, address}]. Tolerates the two
    common shapes (<Store> children, or <Branch> under <SubChain>)."""
    out = []
    for el in root.iter():
        if el.tag.lower().split("}")[-1] not in ("store", "branch"):
            continue
        m = cmap(el)
        sid = (m.get("storeid") or m.get("branchid") or "").strip()
        if not sid:
            continue
        name = (m.get("storename") or m.get("branchname") or "").strip()
        city = (m.get("city") or m.get("cityname") or "").strip()
        addr = (m.get("address") or m.get("storeaddress") or "").strip()
        if not (name or city or addr):
            continue
        out.append({"store_id": sid, "name": name, "city": city, "address": addr})
    return out


# ---------------------------------------------------------------- filenames
TS_RE = re.compile(r"(\d{12,14})(?=\D*$)")
# Cerberus writes the stamp as two fields: ...-<YYYYMMDD>-<HHMMSS>
TS_SPLIT_RE = re.compile(r"(\d{8})\D(\d{4,6})(?=\D*$)")


def file_ts(name):
    """Trailing YYYYMMDDHHMM[SS] stamp in a published filename, if present.

    Handles both the joined form (Bina/Shufersal) and the split date-time form
    (Cerberus) — treating the split form as unstamped made every Cerberus chain
    fall back to lexical ordering and warn about it on every run.
    """
    m = TS_SPLIT_RE.search(name)
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2).ljust(6, "0")[:6], "%Y%m%d%H%M%S")
        except ValueError:
            pass
    m = TS_RE.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1)[:12], "%Y%m%d%H%M")
    except ValueError:
        return None


def store_from_name(name):
    """The store id inside a published filename.

    Layouts differ between (and inside) portals — PriceFull<chain>-<store>-<ts>
    on some tenants, PriceFull<chain>-<subchain>-<store>-<ts> on others — so we
    anchor on the trailing timestamp and take the numeric field just before it,
    rather than counting dashes.
    """
    segs = re.findall(r"\d+", name)
    is_stamp = lambda x: len(x) >= 12 or (len(x) == 8 and x.startswith("20"))
    # Cerberus splits the stamp in two: ...-<YYYYMMDD>-<HHMMSS>. Drop the time
    # half first, otherwise it looks like the store id.
    if (len(segs) >= 3 and 4 <= len(segs[-1]) <= 6
            and len(segs[-2]) == 8 and segs[-2].startswith("20")):
        segs.pop()
    while len(segs) > 1 and is_stamp(segs[-1]):
        segs.pop()
    return segs[-1] if len(segs) >= 2 else None


def store_id_variants(sid, pad=0):
    """The spellings of one store id that may appear in a filename."""
    v = {sid, sid.lstrip("0") or "0"}
    if pad:
        v.add(sid.zfill(pad))
    v.add(sid.zfill(3))
    v.add(sid.zfill(4))
    return v


def pick_latest(names, prefix_re, wanted, pad=0, chain="?"):
    """{stores.json key -> newest filename}. Newest = max parsed timestamp;
    only falls back to lexical order when a stamp is missing."""
    wanted_variants = {k: store_id_variants(k, pad) for k in wanted}
    per_store, undated = {}, False
    rx = re.compile(prefix_re, re.I)
    for n in names:
        if not rx.match(n):
            continue
        raw_sid = store_from_name(n)
        if raw_sid is None:
            continue
        forms = {raw_sid, raw_sid.lstrip("0") or "0"}
        key = next((k for k, variants in wanted_variants.items() if forms & variants), None)
        if key is None:
            continue
        ts = file_ts(n)
        undated = undated or ts is None
        per_store.setdefault(key, []).append((ts, n))
    if not per_store:
        sample = ", ".join(sorted(names)[:5]) or "<none>"
        raise PortalError(
            f"[{chain}] filename pattern {prefix_re!r} matched 0 of {len(names)} listed files "
            f"for stores {sorted(wanted)} — sample: {sample}")
    out = {}
    for key, entries in per_store.items():
        if all(ts for ts, _ in entries):
            out[key] = max(entries, key=lambda e: (e[0], e[1]))[1]
        else:
            out[key] = max(entries, key=lambda e: e[1])[1]   # lexical fallback
    if undated:
        print(f"   ~ {chain}: some filenames carry no timestamp — using lexical order for those")
    return out


# ---------------------------------------------------------------- portals
class Portal:
    """A publisher site. Subclasses own their listing, naming and download."""
    name = "?"
    # regex per portal+kind, defined next to the fetcher that uses it
    patterns = {}

    def __init__(self, cfg):
        self.cfg = cfg
        self.chain = cfg["chain"]
        self.s = requests.Session()
        self.s.headers.update(UA)
        self.t_list, self.t_file = T_LIST, T_FILE

    def list_files(self, kind):
        raise NotImplementedError

    def download(self, name):
        raise NotImplementedError

    def pattern(self, kind):
        return self.patterns[kind]

    def fetch(self, kind, wanted):
        """-> {store key: raw bytes} for the newest file per wanted store."""
        names = self.list_files(kind)
        if not names:
            raise PortalError(f"[{self.chain}] {self.name} listing returned 0 files for kind={kind}")
        picks = pick_latest(names, self.pattern(kind), wanted, self.cfg.get("store_id_pad", 0), self.chain)
        return {sid: self.download(fn) for sid, fn in picks.items()}


class CerberusPortal(Portal):
    """url.publishedprices.co.il — CSRF login, DataTables dir listing."""
    name = "cerberus"
    BASE = "https://url.publishedprices.co.il"
    # PriceFull<chain>[-<subchain>]-<store>-<ts>.gz — the store field's
    # position varies by tenant, so the shape is checked here and the id is
    # resolved by store_from_name()
    patterns = {
        "price":  r"^pricefull\d+-\d",
        "promo":  r"^promofull\d+-\d",
        "stores": r"^stores(?:full)?\d",
    }

    def __init__(self, cfg):
        super().__init__(cfg)
        self.s.verify = False        # portal cert chain is incomplete
        self.BASE = cfg.get("base", self.BASE)   # some tenants sit on another host
        self._names = None
        self._subdir = ""                        # set when the files live one level down

    def _token(self, path):
        r = self.s.get(f"{self.BASE}{path}", timeout=self.t_list)
        m = re.search(r'name="csrftoken" content="([^"]+)"', r.text)
        if not m:
            raise PortalError(f"[{self.chain}] no csrftoken at {path} (HTTP {r.status_code})")
        return m.group(1)

    def _login(self):
        tok = self._token("/login")
        user = self.cfg.get("username") or self.chain
        self.s.post(f"{self.BASE}/login/user",
                    data={"r": "", "username": user, "password": self.cfg.get("password", ""),
                          "Submit": "Sign in", "csrftoken": tok}, timeout=self.t_list)
        tok2 = self._token("/file")
        self._tok, self._user = tok2, user
        cd = self.cfg.get("cd", "/")
        rows = self._dir(cd)
        self._names = self._published(rows)
        if not self._names:
            # An empty root does not mean an empty tenant: some publish one level
            # down. A folder row is not a file — "prices" is a directory, while
            # "PriceFull...gz" is the thing we want.
            subs = [n for n in (r.get("fname") or r.get("name") or "" for r in rows)
                    if n and n not in (".", "..") and "." not in n]
            for sub in subs[:6]:
                found = self._published(self._dir(cd.rstrip("/") + "/" + sub))
                if found:
                    self._subdir, self._names = sub, found
                    print(f"   ~ {self.chain}: files found in subdirectory {sub!r}", flush=True)
                    break
            if not self._names:
                raise PortalError(
                    f"[{self.chain}] logged in as {user!r} but found no published files"
                    + (f"; subdirectories tried: {subs[:6]}" if subs else " and no subdirectories"))

    @staticmethod
    def _published(rows):
        """Rows that are actually published files, not folders."""
        names = [row.get("fname") or row.get("name") or "" for row in rows
                 if str(row.get("type", "")).lower() != "dir"]
        return [n for n in names
                if n and "." in n and re.match(r"^(price|promo|stores)", n, re.I)]

    def _dir(self, cd):
        r = self.s.post(f"{self.BASE}/file/json/dir",
                        data={"sEcho": "1", "iColumns": "5", "sColumns": "", "iDisplayStart": "0",
                              "iDisplayLength": "100000", "cd": cd, "csrftoken": self._tok},
                        headers={"X-Requested-With": "XMLHttpRequest"}, timeout=self.t_list)
        try:
            rows = r.json().get("aaData", [])
        except ValueError:
            raise PortalError(f"[{self.chain}] dir listing was not JSON — login for "
                              f"user {self._user!r} probably failed (HTTP {r.status_code})")
        return [row for row in rows if isinstance(row, dict)]

    def list_files(self, kind):
        if self._names is None:
            self._login()
        rx = re.compile({"price": r"^pricefull", "promo": r"^promofull",
                         "stores": r"^stores"}[kind], re.I)
        return [n for n in self._names if rx.match(n)]

    def download(self, name):
        path = f"{self._subdir}/{name}" if self._subdir else name
        return self.s.get(f"{self.BASE}/file/d/{path}", timeout=self.t_file).content


class BinaPortal(Portal):
    """<prefix>.binaprojects.com — JSON listing, two-step download."""
    name = "bina"
    FILETYPE = {"price": 4, "promo": 5, "stores": 6}
    patterns = {                     # PriceFull<chain>-<store>-<ts>.gz
        "price":  r"^pricefull\d+-\d",
        "promo":  r"^promofull\d+-\d",
        "stores": r"^stores(?:full)?\d",
    }

    def base(self):
        return f"http://{self.cfg['prefix']}.binaprojects.com/"

    def list_files(self, kind):
        params = {"_": self.cfg["chain_id"], "wReshet": "הכל", "WFileType": self.FILETYPE[kind],
                  "WDate": "", "WStore": ""}
        r = self.s.get(self.base() + "MainIO_Hok.aspx", params=params, timeout=self.t_list)
        try:
            rows = r.json()
        except ValueError:
            raise PortalError(f"[{self.chain}] bina listing was not JSON (HTTP {r.status_code})")
        names = [e.get("FileNm", "") for e in rows if e.get("FileNm")]
        if not names and kind == "stores":       # some tenants only expose stores in the full listing
            params["WFileType"] = 0
            r = self.s.get(self.base() + "MainIO_Hok.aspx", params=params, timeout=self.t_list)
            try:
                names = [e.get("FileNm", "") for e in r.json() if e.get("FileNm")]
            except ValueError:
                names = []
            names = [n for n in names if n.lower().startswith("stores")]
        return names

    def download(self, name):
        rr = self.s.get(self.base() + "Download.aspx", params={"FileNm": name}, timeout=self.t_list)
        try:
            url = json.loads(rr.content)[0]["SPath"]
        except Exception:
            raise PortalError(f"[{self.chain}] no download path for {name} (HTTP {rr.status_code})")
        return self.s.get(url, timeout=self.t_file).content


class ShufersalPortal(Portal):
    """prices.shufersal.co.il — no login, paginated HTML, blob-storage links."""
    name = "shufersal"
    BASE = "https://prices.shufersal.co.il"
    CATID = {"price": 2, "promo": 4, "stores": 5}
    MAX_PAGES = 60
    patterns = {                     # PriceFull<chain>-<store>-<ts>.gz
        "price":  r"^pricefull\d+-\d",
        "promo":  r"^promofull\d+-\d",
        "stores": r"^stores(?:full)?\d",
    }
    HREF = re.compile(r'href="(https?://[^"]+?/([^"/?]+\.(?:gz|xml|zip))(?:\?[^"]*)?)"', re.I)

    def __init__(self, cfg):
        super().__init__(cfg)
        self.BASE = cfg.get("base", self.BASE)   # the same platform serves other chains
        self._urls = {}

    def list_files(self, kind):
        self._urls = {}
        seen_pages = 0
        for page in range(1, self.MAX_PAGES + 1):
            r = self.s.get(f"{self.BASE}/FileObject/UpdateCategory",
                           params={"catID": self.CATID[kind], "storeId": 0, "page": page}, timeout=self.t_list)
            if r.status_code != 200:
                break
            found = self.HREF.findall(r.text)
            if not found:
                break
            new = 0
            for url, fname in found:
                if fname not in self._urls:
                    # hrefs arrive HTML-escaped; a literal "&amp;" in the SAS
                    # query makes blob storage answer with an <Error> document
                    self._urls[fname] = html.unescape(url)
                    new += 1
            seen_pages += 1
            if not new:
                break
        if not self._urls and seen_pages == 0:
            raise PortalError(f"[{self.chain}] shufersal listing unreachable for kind={kind}")
        return list(self._urls)

    def download(self, name):
        return self.s.get(self._urls[name], timeout=self.t_file).content


class HtmlIndexPortal(Portal):
    """A plain HTML index page linking straight to the archives.

    Covers the smaller publishers (laibcatalog / matrixcatalog style) that just
    serve one page of <a href="...PriceFull....gz">. Config: {"base": url}, and
    optionally {"query": "?..."} when the listing needs parameters.
    """
    name = "htmlindex"
    patterns = {
        "price":  r"^pricefull\d*",
        "promo":  r"^promofull\d*",
        "stores": r"^stores(?:full)?\d*",
    }
    # the extension is often followed by a query string (tokens, SAS, cache busters)
    HREF = re.compile(r'''href=["']([^"']+?\.(?:gz|zip|xml)(?:\?[^"']*)?)["']''', re.I)
    # some publishers ship the names in the page text and build the href in JS;
    # then the name itself is the listing and "file_url" says how to fetch it.
    # "url_vars" pulls the rest of the path out of the page (Carrefour keeps the
    # day's files under a dated folder named in a <script> const).
    NAME = re.compile(r"\b((?:Price|Promo|Stores)\w*?\d[\w-]*\.(?:gz|zip|xml))\b", re.I)
    KIND_RE = {"price": r"^pricefull", "promo": r"^promofull", "stores": r"^stores"}
    MAX_PAGES = 40

    def __init__(self, cfg):
        super().__init__(cfg)
        self.s.verify = False
        self._urls = {}

    def page(self, n=None):
        url = self.cfg["base"] + self.cfg.get("query", "")
        if n is None:
            return url
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}{self.cfg.get('page_param', 'page')}={n}"

    def list_files(self, kind):
        self._urls = {}
        paginate = bool(self.cfg.get("paginate"))
        tmpl = self.cfg.get("file_url")          # "…/{name}" when hrefs are built in JS
        vars_ = {}
        for n in range(1, (self.MAX_PAGES if paginate else 1) + 1):
            url = self.page(n if paginate else None)
            r = self.s.get(url, timeout=self.t_list)
            if r.status_code != 200:
                if n == 1:
                    raise PortalError(f"[{self.chain}] {url} -> HTTP {r.status_code}")
                break
            new = 0
            for href in self.HREF.findall(r.text):
                href = html.unescape(href)
                fname = href.split("/")[-1].split("?")[0]
                if fname not in self._urls:
                    self._urls[fname] = urljoin(url, href)
                    new += 1
            if tmpl and not vars_:
                vars_ = self._url_vars(r.text)
            for fname in self.NAME.findall(r.text) if tmpl else ():
                if fname not in self._urls:
                    self._urls[fname] = urljoin(url, tmpl.format(name=fname, **vars_))
                    new += 1
            if not new:                      # same page again, or the end of the list
                break
        if not self._urls:
            raise PortalError(f"[{self.chain}] {self.page()} listed no archive links")
        rx = re.compile(self.KIND_RE[kind], re.I)
        # one index page can serve several chains (Nibit hosts many): without the
        # chain-id filter another chain's store ids would be picked up as ours
        cid = str(self.cfg.get("chain_id") or "")
        names = [n for n in self._urls if rx.match(n) and (not cid or cid in n)]
        if cid and not names and any(rx.match(n) for n in self._urls):
            raise PortalError(f"[{self.chain}] index has {kind} files but none for "
                              f"chain_id {cid}; sample: {sorted(self._urls)[:3]}")
        return names

    def _url_vars(self, text):
        """Values the download path needs, scraped from the page itself."""
        out = {}
        for key, pattern in (self.cfg.get("url_vars") or {}).items():
            m = re.search(pattern, text)
            if not m:
                raise PortalError(f"[{self.chain}] {self.page()} does not contain "
                                  f"{key!r} (pattern {pattern!r}) — the download "
                                  f"path cannot be built")
            out[key] = m.group(1)
        return out

    def download(self, name):
        return self.s.get(self._urls[name], timeout=self.t_file).content


class NibitPortal(Portal):
    """laibcatalog.co.il — the Nibit portal (ויקטורי / מחסני השוק / ח. כהן).

    This used to live on matrixcatalog.co.il, a domain that no longer exists at
    all: the .co.il registry itself answers NXDOMAIN for it, so no network can
    reach it and no hosts-file trick can help. The same NBCompetitionRegulations
    page now sits on laibcatalog.co.il, but that page is an ASP.NET grid that
    only fills in on postback — while the very same host also serves a plain
    JSON API, one listing call per chain, with a direct URL per file. We use the
    API: no viewstate, no pagination, no HTML parsing.

    Config: {"portal": "nibit", "chain_id": "<edi>"} — the chain id doubles as
    the API's `edi` parameter and as the folder its files are served from, which
    is what keeps three chains on one host from reading each other's files.
    """
    name = "nibit"
    BASE = "https://laibcatalog.co.il"
    patterns = {                     # PriceFull<chain>-<subchain>-<store>-<date>-<time>.gz
        "price":  r"^pricefull\d+-\d",
        "promo":  r"^promofull\d+-\d",
        "stores": r"^stores(?:full)?\d",
    }
    KIND_RE = {"price": r"^pricefull", "promo": r"^promofull", "stores": r"^stores"}

    def __init__(self, cfg):
        super().__init__(cfg)
        self.BASE = str(cfg.get("base", self.BASE)).rstrip("/")
        self._names = None

    def _chain_id(self):
        cid = str(self.cfg.get("chain_id") or "")
        if not cid:
            raise PortalError(f"[{self.chain}] the nibit portal needs a chain_id "
                              f"(it is the API's edi parameter)")
        return cid

    def _listing(self):
        """Every file this chain publishes, in one call."""
        if self._names is not None:
            return self._names
        cid = self._chain_id()
        r = self.s.get(f"{self.BASE}/webapi/api/getfiles", params={"edi": cid}, timeout=self.t_list)
        try:
            rows = r.json()
        except ValueError:
            raise PortalError(f"[{self.chain}] getfiles for chain_id {cid} was not JSON "
                              f"(HTTP {r.status_code})")
        if isinstance(rows, dict):
            # the API answers an unknown chain with {"message": "FilesRootPath is invalid"}
            raise PortalError(f"[{self.chain}] getfiles rejected chain_id {cid}: "
                              f"{rows.get('message') or rows} (HTTP {r.status_code})")
        self._names = [e["fileName"] for e in rows
                       if isinstance(e, dict) and e.get("fileName")]
        return self._names

    def list_files(self, kind):
        rx = re.compile(self.KIND_RE[kind], re.I)
        return [n for n in self._listing() if rx.match(n)]

    def download(self, name):
        return self.s.get(f"{self.BASE}/webapi/{self._chain_id()}/{name}",
                          timeout=self.t_file).content


PORTALS = {p.name: p for p in (CerberusPortal, BinaPortal, ShufersalPortal,
                              HtmlIndexPortal, NibitPortal)}


def make_portal(cfg):
    try:
        return PORTALS[cfg["portal"]](cfg)
    except KeyError:
        raise PortalError(f"[{cfg['chain']}] unknown portal {cfg.get('portal')!r} "
                          f"(known: {', '.join(sorted(PORTALS))})")


# ---------------------------------------------------------------- config
def load_config(path="stores.json"):
    raw = json.load(open(path, encoding="utf-8"))
    chains = raw.get("chains", raw)          # tolerate the old flat shape
    out = {}
    for chain, v in chains.items():
        cfg = dict(v)
        cfg["chain"] = chain
        cfg.setdefault("portal", "cerberus")
        cfg["stores"] = v.get("stores", {}) or {}
        out[chain] = cfg
    return out


def active_chains(cfgs, only=None, local="all"):
    """Configured, enabled, and actually carrying at least one branch.

    `local` picks what to do with chains marked "local_only" in stores.json —
    the ones whose portal refuses connections from outside Israel, so a hosted
    runner can never fetch them however the wiring is written. "all" (the
    default, i.e. a run from a machine that can reach them) takes everything,
    "skip" leaves them out so a scheduled run is not permanently amber, and
    "only" takes nothing else, for the best-effort step that exists to notice
    the day the block lifts.
    """
    out = {}
    for chain, cfg in cfgs.items():
        if only and chain not in only:
            continue
        if cfg.get("enabled") is False:
            print(f"   - {chain}: disabled in stores.json, skipping")
            continue
        if not cfg["stores"]:
            print(f"   - {chain}: no branches configured yet (run discover.py), skipping")
            continue
        if local == "skip" and cfg.get("local_only"):
            print(f"   - {chain}: local-only (its portal refuses hosted runners), skipping")
            continue
        if local == "only" and not cfg.get("local_only"):
            continue
        out[chain] = cfg
    return out


# ---------------------------------------------------------------- runner
def run_chains(cfgs, kind, parse_fn, only=None, local="all"):
    """Fetch+parse every chain, isolated. -> (data, failures, attempted)

    data:     {chain: {store_id: [parsed rows]}}
    failures: [(chain, message)]  — one bad chain never stops the others.
    """
    data, failures = {}, []
    chains = active_chains(cfgs, only, local)
    for chain, cfg in chains.items():
        wanted = set(cfg["stores"])
        try:
            print(f">> {chain}: fetching {kind} for {len(wanted)} store(s) via {cfg['portal']}...", flush=True)
            raws = make_portal(cfg).fetch(kind, wanted)
            missing = wanted - set(raws)
            per_store = {}
            for sid, raw in raws.items():
                try:
                    per_store[sid] = parse_fn(parse_xml(raw))
                except Exception as e:
                    failures.append((chain, f"store {sid}: parse failed: {type(e).__name__}: {e}"))
            empty = [sid for sid, rows in per_store.items() if not rows]
            if missing:
                failures.append((chain, f"no {kind} file found for store(s) {sorted(missing)}"))
            if empty:
                failures.append((chain, f"0 {kind} rows parsed for store(s) {sorted(empty)}"))
            if per_store:
                data[chain] = per_store
        except Exception as e:
            failures.append((chain, f"{type(e).__name__}: {e}"))
            print(f"   !! {chain} failed: {e}")
    return data, failures, len(chains)


def report(data, failures, chains_attempted, label="ETL"):
    """Print the run summary. -> process exit code."""
    print(f"\n== {label} SUMMARY ==")
    for chain, stores in sorted(data.items()):
        for sid, rows in sorted(stores.items()):
            print(f"   {chain}/{sid}: {len(rows)} rows")
    ok_chains = sorted(data)
    print(f"   chains ok: {len(ok_chains)}/{chains_attempted} {ok_chains}")
    if failures:
        print(f"\n== {len(failures)} FAILURE(S) ==")
        for chain, msg in failures:
            print(f"   !! {chain}: {msg}")
    if chains_attempted and not ok_chains:
        print("\n!! every chain failed — exiting non-zero")
        return 1
    return 0


def cli_args(argv):
    dry = "--dry-run" in argv
    only = None
    if "--chain" in argv:
        only = {c for c in argv[argv.index("--chain") + 1].split(",") if c}
    # see active_chains(): --skip-local-only for the scheduled run, and
    # --only-local-only for the best-effort step that follows it
    local = ("skip" if "--skip-local-only" in argv else
             "only" if "--only-local-only" in argv else "all")
    return dry, only, local


def db_uri():
    uri = os.environ.get("SUPABASE_DB_URI")
    if uri:
        return uri
    if os.path.exists(".env"):
        return open(".env").read().split("=", 1)[1].strip()
    raise SystemExit("no SUPABASE_DB_URI (env or .env) — pass --dry-run to fetch without writing")
