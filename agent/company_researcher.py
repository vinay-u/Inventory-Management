#!/usr/bin/env python3
import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
import tldextract

try:
    import dateparser  # type: ignore
except Exception:  # pragma: no cover
    dateparser = None


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

REQUEST_TIMEOUT_SECS = 15

SOCIAL_HOSTS = {
    "linkedin.com": "linkedin",
    "x.com": "twitter",
    "twitter.com": "twitter",
    "facebook.com": "facebook",
    "instagram.com": "instagram",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "github.com": "github",
    "gitlab.com": "gitlab",
    "tiktok.com": "tiktok",
    "medium.com": "medium",
    "crunchbase.com": "crunchbase",
    "angel.co": "angel",
    "glassdoor.com": "glassdoor",
}

TECH_SIGNATURES = {
    "WordPress": ["wp-content", "wp-includes", "wordpress"],
    "Shopify": ["cdn.shopify.com", "myshopify.com", "shopify"],
    "Wix": ["wixstatic.com", "wix.com"],
    "Squarespace": ["squarespace.com", "static1.squarespace.com"],
    "Webflow": ["webflow.js", "webflow.io"],
    "GTM": ["gtm.js", "googletagmanager.com"],
    "Google Analytics": ["analytics.js", "gtag/js", "ga.js"],
    "HubSpot": ["js.hs-", "hs-analytics", "hs-scripts.com"],
    "Segment": ["cdn.segment.com", "analytics.min.js"],
    "Cloudflare": ["cloudflare.com", "cloudflareinsights.com"],
    "Typekit / Adobe Fonts": ["use.typekit.net"],
    "Intercom": ["widget.intercom.io"],
    "Crisp": ["client.crisp.chat"],
    "Slack": ["slack.com"],
}

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
PHONE_REGEX = re.compile(r"\+?\d[\d\s().-]{7,}\d")
FOUNDED_REGEX = re.compile(r"(founded\s+in\s+|since\s+)(\d{4})", re.IGNORECASE)
HQ_REGEX = re.compile(r"headquarters?\s*(?:in|:)\s*([A-Za-z\s,.-]{3,})", re.IGNORECASE)
EMPLOYEE_RANGE_REGEX = re.compile(r"(\d{1,3},?\d{0,3}|\d{1,3})\s*[-–—to]{1,3}\s*(\d{1,3},?\d{0,3}|\d{1,3})\s*employees", re.IGNORECASE)

PAIN_HEADINGS = re.compile(
    r"\b(pain|problem|challenge|struggle|issues?|why\s+us|why\s+we|we\s+solve|what\s+we\s+solve|benefits|value)\b",
    re.IGNORECASE,
)
PRODUCT_KEYWORDS = re.compile(r"\b(product|products|solution|solutions|platform|suite|features)\b", re.IGNORECASE)


@dataclass
class CompanyProfile:
    name: Optional[str]
    website: Optional[str]
    linkedin_url: Optional[str]
    description: Optional[str]
    industry: Optional[str]
    headquarters: Optional[str]
    founding_year: Optional[int]
    employee_range: Optional[str]
    emails: List[str]
    phones: List[str]
    social_profiles: Dict[str, List[str]]
    technologies: List[str]
    logos: List[str]
    crunchbase_url: Optional[str]
    schema_org: Optional[dict]
    value_proposition: Optional[str]
    pain_points: List[str]
    products: List[Dict[str, Optional[str]]]


def normalize_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url
    return url


def get_domain(url: str) -> str:
    extract = tldextract.extract(url)
    if not extract.suffix:
        return extract.domain
    return f"{extract.domain}.{extract.suffix}"


def same_domain(url: str, base_domain: str) -> bool:
    try:
        return get_domain(url) == base_domain
    except Exception:
        return False


def http_get(url: str) -> Optional[requests.Response]:
    try:
        resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=REQUEST_TIMEOUT_SECS, allow_redirects=True)
        if resp.status_code >= 400:
            return None
        return resp
    except Exception:
        return None


def parse_schema_org(soup: BeautifulSoup) -> Optional[dict]:
    json_ld_nodes = soup.find_all("script", attrs={"type": "application/ld+json"})
    for node in json_ld_nodes:
        try:
            data = json.loads(node.string or node.text or "{}")
        except Exception:
            continue
        # Some pages wrap multiple objects in a list
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            obj_type = obj.get("@type")
            if isinstance(obj_type, list):
                types = [t.lower() for t in obj_type if isinstance(t, str)]
            elif isinstance(obj_type, str):
                types = [obj_type.lower()]
            else:
                types = []
            if any(t in {"organization", "corporation", "localbusiness", "brand", "ngo"} for t in types):
                return obj
    return None


def extract_meta(soup: BeautifulSoup, names: List[Tuple[str, str]]) -> Optional[str]:
    for key, value in names:
        if key == "name":
            tag = soup.find("meta", attrs={"name": value})
        else:
            tag = soup.find("meta", attrs={"property": value})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return None


def extract_social_links(soup: BeautifulSoup) -> Dict[str, List[str]]:
    social: Dict[str, List[str]] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        for host, platform in SOCIAL_HOSTS.items():
            if host in href:
                social.setdefault(platform, [])
                if href not in social[platform]:
                    social[platform].append(href)
    return social


def detect_technologies(soup: BeautifulSoup) -> List[str]:
    found: List[str] = []
    haystack: List[str] = []
    # Collect script src, link hrefs, meta generator, and inline HTML as small sample
    for script in soup.find_all("script"):
        src = script.get("src")
        if src:
            haystack.append(src)
        text = script.string or ""
        if text and len(text) < 1000:
            haystack.append(text)
    for link in soup.find_all("link"):
        href = link.get("href")
        if href:
            haystack.append(href)
    generator = extract_meta(soup, [("name", "generator")])
    if generator:
        haystack.append(generator)
    sample_html = soup.get_text(" ")
    haystack.append(sample_html[:3000])

    combined = "\n".join(haystack).lower()
    for tech, signatures in TECH_SIGNATURES.items():
        if any(sig.lower() in combined for sig in signatures):
            found.append(tech)
    return sorted(list(dict.fromkeys(found)))


def extract_emails(text: str, domain: Optional[str]) -> List[str]:
    emails = set(m.group(0).lower() for m in EMAIL_REGEX.finditer(text))
    if domain:
        filtered = {e for e in emails if e.endswith("@" + domain) or domain in e.split("@")[-1]}
        if filtered:
            emails = filtered
    return sorted(emails)


def extract_phones(text: str) -> List[str]:
    phones = set()
    for m in PHONE_REGEX.finditer(text):
        phone = re.sub(r"\s+", " ", m.group(0)).strip()
        if len(re.sub(r"\D", "", phone)) >= 8:
            phones.add(phone)
    return sorted(phones)


def guess_founding_year(text: str) -> Optional[int]:
    # Direct regex first
    m = FOUNDED_REGEX.search(text)
    if m:
        try:
            return int(m.group(2))
        except Exception:
            pass
    # Use dateparser as fallback
    if dateparser:
        for phrase in re.findall(r"founded[^.\n]{0,60}", text, flags=re.IGNORECASE):
            dt = dateparser.parse(phrase, settings={"PREFER_DATES_FROM": "past"})
            if dt and 1800 <= dt.year <= 2100:
                return dt.year
    return None


def guess_headquarters(text: str) -> Optional[str]:
    m = HQ_REGEX.search(text)
    if m:
        return m.group(1).strip(" .,-")
    return None


def guess_employee_range(text: str) -> Optional[str]:
    m = EMPLOYEE_RANGE_REGEX.search(text)
    if m:
        return f"{m.group(1)}-{m.group(2)} employees"
    return None


def best_description(soup: BeautifulSoup, schema_org: Optional[dict]) -> Optional[str]:
    # Priority: schema description -> og:description -> twitter:description -> meta description -> title
    if schema_org and isinstance(schema_org.get("description"), str):
        desc = schema_org.get("description").strip()
        if desc:
            return desc
    og = extract_meta(soup, [("property", "og:description")])
    if og:
        return og
    tw = extract_meta(soup, [("name", "twitter:description")])
    if tw:
        return tw
    meta_desc = extract_meta(soup, [("name", "description")])
    if meta_desc:
        return meta_desc
    title = soup.title.string.strip() if soup.title and soup.title.string else None
    return title


def best_name(soup: BeautifulSoup, schema_org: Optional[dict], website_url: str) -> Optional[str]:
    # Priority: schema name -> og:site_name -> og:title -> title -> domain
    if schema_org and isinstance(schema_org.get("name"), str):
        n = schema_org.get("name").strip()
        if n:
            return n
    site_name = extract_meta(soup, [("property", "og:site_name")])
    if site_name:
        return site_name
    og_title = extract_meta(soup, [("property", "og:title")])
    if og_title:
        return og_title
    title = soup.title.string.strip() if soup.title and soup.title.string else None
    if title:
        return title
    return get_domain(website_url)


def extract_logos(soup: BeautifulSoup, schema_org: Optional[dict]) -> List[str]:
    logos: List[str] = []
    if schema_org and schema_org.get("logo"):
        logo = schema_org.get("logo")
        if isinstance(logo, str):
            logos.append(logo)
        elif isinstance(logo, dict) and "url" in logo:
            logos.append(logo["url"]) 
    for rel in ["icon", "shortcut icon", "apple-touch-icon"]:
        for link in soup.find_all("link", rel=lambda v: isinstance(v, str) and rel in v.lower()):
            href = link.get("href")
            if href and href not in logos:
                logos.append(href)
    return logos


def try_fetch_about_page(base_url: str) -> Optional[BeautifulSoup]:
    candidates = [
        "about",
        "about-us",
        "company",
        "who-we-are",
        "en/about",
        "en/company",
        "our-story",
        "team",
    ]
    for path in candidates:
        url = base_url.rstrip("/") + "/" + path
        resp = http_get(url)
        if resp and resp.text:
            return BeautifulSoup(resp.text, "lxml")
        time.sleep(0.2)
    return None


def parse_address_from_schema(schema_org: Optional[dict]) -> Optional[str]:
    if not schema_org:
        return None
    address = schema_org.get("address")
    if isinstance(address, str):
        return address
    if isinstance(address, dict):
        parts = [
            address.get("streetAddress"),
            address.get("addressLocality"),
            address.get("addressRegion"),
            address.get("postalCode"),
            address.get("addressCountry"),
        ]
        text = ", ".join([p for p in parts if isinstance(p, str) and p.strip()])
        return text or None
    return None


def safe_get(d: dict, key: str) -> Optional[str]:
    v = d.get(key)
    return v if isinstance(v, str) and v.strip() else None


def analyze_linkedin(linkedin_url: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if not linkedin_url:
        return None, None
    resp = http_get(linkedin_url)
    if not resp or not resp.text:
        return None, None
    soup = BeautifulSoup(resp.text, "lxml")
    # Many public LinkedIn pages include og:description like "Company | X followers on LinkedIn. ..."
    og_desc = extract_meta(soup, [("property", "og:description")])
    employee_range = guess_employee_range(og_desc or "") if og_desc else None
    # Try to infer industry from og:title or og:description bits
    industry = None
    title = extract_meta(soup, [("property", "og:title")]) or ""
    m = re.search(r" on LinkedIn\.?\s*(.*)$", og_desc or "")
    if m:
        tail = m.group(1)
        # Naive pick first sentence fragment as description/industry hint
        if len(tail) > 8:
            industry = tail.split(".")[0][:140].strip()
    return industry, employee_range


# --- New: value proposition, pain points, and products ---

def extract_value_proposition(soup: BeautifulSoup, fallback_desc: Optional[str]) -> Optional[str]:
    # Prefer prominent hero messaging: first H1 and nearby paragraph
    first_h1 = soup.find("h1")
    if first_h1 and first_h1.get_text(strip=True):
        h1_text = first_h1.get_text(" ", strip=True)
        # Find a sibling paragraph or next paragraph
        para = first_h1.find_next(["p", "div"])
        para_text = None
        if para:
            para_text = para.get_text(" ", strip=True)[:200]
        if para_text and len(para_text) >= 20:
            return f"{h1_text} — {para_text}"
        if h1_text:
            return h1_text
    # Use OpenGraph or meta description as fallback
    og = extract_meta(soup, [("property", "og:description")])
    if og:
        return og
    if fallback_desc:
        return fallback_desc
    title = soup.title.string.strip() if soup.title and soup.title.string else None
    return title


def section_text_after_heading(heading) -> str:
    buf: List[str] = []
    for sib in heading.find_all_next():
        if getattr(sib, "name", None) in {"h1", "h2", "h3"}:
            break
        if getattr(sib, "name", None) in {"p", "li", "div"}:
            txt = sib.get_text(" ", strip=True)
            if txt:
                buf.append(txt)
        if len(" ".join(buf)) > 600:
            break
    return " ".join(buf)


def extract_pain_points_from_soup(soup: BeautifulSoup) -> List[str]:
    pains: List[str] = []
    # Look for headings that indicate challenges or problems
    for heading in soup.find_all(["h1", "h2", "h3"]):
        text = heading.get_text(" ", strip=True)
        if not text or not PAIN_HEADINGS.search(text):
            continue
        # Collect following list items or short paragraphs
        collected: List[str] = []
        ul = heading.find_next(["ul", "ol"]) if heading else None
        if ul:
            for li in ul.find_all("li", limit=6):
                li_text = li.get_text(" ", strip=True)
                if li_text and 10 <= len(li_text) <= 240:
                    collected.append(li_text)
        if not collected:
            sec = section_text_after_heading(heading)
            if sec:
                # Split into sentence-like chunks
                parts = re.split(r"(?<=[.!?])\s+", sec)
                for p in parts:
                    p = p.strip()
                    if 15 <= len(p) <= 220 and any(k in p.lower() for k in ["problem", "challenge", "struggle", "pain", "waste", "manual", "slow", "inefficient", "costly"]):
                        collected.append(p)
        for c in collected:
            if c not in pains:
                pains.append(c)
        if len(pains) >= 8:
            break
    return pains[:8]


def collect_product_links(soup: BeautifulSoup, base_url: str, base_domain: str) -> List[str]:
    links: List[str] = []
    for a in soup.find_all("a", href=True):
        txt = a.get_text(" ", strip=True)
        href = a["href"].strip()
        if not href:
            continue
        if not PRODUCT_KEYWORDS.search(txt) and not PRODUCT_KEYWORDS.search(href):
            continue
        abs_url = urljoin(base_url, href)
        if same_domain(abs_url, base_domain) and abs_url not in links and len(abs_url) < 200:
            # Avoid pure anchors or mailto
            if abs_url.startswith("http") and "mailto:" not in abs_url and "#" not in a["href"]:
                links.append(abs_url)
        if len(links) >= 12:
            break
    return links


def parse_product_from_schema(schema_obj: dict) -> Optional[Dict[str, Optional[str]]]:
    obj_type = schema_obj.get("@type")
    types = []
    if isinstance(obj_type, list):
        types = [t.lower() for t in obj_type if isinstance(t, str)]
    elif isinstance(obj_type, str):
        types = [obj_type.lower()]
    if not any(t in {"product", "offer", "service"} for t in types):
        return None
    name = safe_get(schema_obj, "name")
    desc = safe_get(schema_obj, "description")
    url = safe_get(schema_obj, "url")
    return {"name": name, "description": desc, "url": url}


def extract_products_on_page(soup: BeautifulSoup, page_url: str) -> List[Dict[str, Optional[str]]]:
    products: List[Dict[str, Optional[str]]] = []
    # From JSON-LD
    for node in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(node.string or node.text or "{}")
        except Exception:
            continue
        objs = data if isinstance(data, list) else [data]
        for obj in objs:
            if isinstance(obj, dict):
                prod = parse_product_from_schema(obj)
                if prod and prod not in products:
                    if not prod.get("url"):
                        prod["url"] = page_url
                    products.append(prod)
    # From visible cards or lists: look for sections with product keywords
    cards = []
    for section in soup.find_all(["section", "div", "article"]):
        header = section.find(["h2", "h3", "h4"]) if section else None
        header_txt = header.get_text(" ", strip=True).lower() if header else ""
        if header and PRODUCT_KEYWORDS.search(header_txt):
            # Gather first few item blocks
            for item in section.find_all(["article", "div", "li"], limit=6):
                title_tag = item.find(["h3", "h4", "strong"]) or item.find("a")
                desc_tag = item.find("p")
                title = title_tag.get_text(" ", strip=True)[:120] if title_tag else None
                desc = desc_tag.get_text(" ", strip=True)[:280] if desc_tag else None
                if title and len(title) >= 2:
                    url = None
                    a = item.find("a", href=True) or title_tag if title_tag and getattr(title_tag, "name", None) == "a" and title_tag.get("href") else None
                    if a and a.get("href"):
                        url = urljoin(page_url, a.get("href"))
                    cards.append({"name": title, "description": desc, "url": url})
            break
    products.extend(cards)
    # Fallback to page title for a single product page
    if not products:
        title = soup.title.get_text(strip=True)[:120] if soup.title else None
        meta_desc = extract_meta(soup, [("name", "description")])
        if title or meta_desc:
            products.append({"name": title, "description": meta_desc, "url": page_url})
    # Deduplicate by name
    dedup: Dict[str, Dict[str, Optional[str]]] = {}
    for p in products:
        key = (p.get("name") or "").lower()
        if key and key not in dedup:
            dedup[key] = p
    return list(dedup.values())[:8]


def analyze_products(website_url: str, soup: BeautifulSoup, about_soup: Optional[BeautifulSoup]) -> List[Dict[str, Optional[str]]]:
    base_domain = get_domain(website_url)
    candidates = collect_product_links(soup, website_url, base_domain)
    if about_soup:
        candidates += [u for u in collect_product_links(about_soup, website_url, base_domain) if u not in candidates]
    products: List[Dict[str, Optional[str]]] = []
    # Also check if homepage JSON-LD declares products
    products += extract_products_on_page(soup, website_url)
    seen_pages = set()
    for url in candidates[:6]:
        if url in seen_pages:
            continue
        seen_pages.add(url)
        resp = http_get(url)
        if not resp or not resp.text:
            continue
        psoup = BeautifulSoup(resp.text, "lxml")
        products.extend(extract_products_on_page(psoup, url))
        time.sleep(0.2)
    # Deduplicate by name/url
    unique: Dict[Tuple[Optional[str], Optional[str]], Dict[str, Optional[str]]] = {}
    for p in products:
        key = ((p.get("name") or "").lower(), (p.get("url") or "").lower())
        if key not in unique:
            unique[key] = p
    return list(unique.values())[:12]

# --- end new ---


def build_profile(website_url: str, linkedin_url: Optional[str]) -> CompanyProfile:
    resp = http_get(website_url)
    if not resp or not resp.text:
        raise RuntimeError(f"Failed to fetch website: {website_url}")

    soup = BeautifulSoup(resp.text, "lxml")
    schema_org = parse_schema_org(soup)

    domain = get_domain(website_url)
    description = best_description(soup, schema_org)
    name = best_name(soup, schema_org, website_url)
    social = extract_social_links(soup)
    tech = detect_technologies(soup)
    logos = extract_logos(soup, schema_org)

    text_content = soup.get_text(" ")
    emails = extract_emails(text_content, domain)
    phones = extract_phones(text_content)

    # Address / HQ
    headquarters = parse_address_from_schema(schema_org)
    founding_year = None

    # About page heuristics
    about_soup = try_fetch_about_page(website_url)
    if about_soup:
        about_text = about_soup.get_text(" ")
        if not description:
            description = best_description(about_soup, parse_schema_org(about_soup)) or description
        if not headquarters:
            headquarters = guess_headquarters(about_text) or headquarters
        founding_year = guess_founding_year(about_text) or founding_year
        emails = sorted(set(emails) | set(extract_emails(about_text, domain)))
        phones = sorted(set(phones) | set(extract_phones(about_text)))
        social_about = extract_social_links(about_soup)
        for k, vals in social_about.items():
            social.setdefault(k, [])
            for v in vals:
                if v not in social[k]:
                    social[k].append(v)

    # Schema organization extras
    industry = None
    if schema_org:
        industry = safe_get(schema_org, "industry") or industry
        founding_date = safe_get(schema_org, "foundingDate")
        if not founding_year and founding_date:
            m = re.search(r"(\d{4})", founding_date)
            if m:
                try:
                    founding_year = int(m.group(1))
                except Exception:
                    pass
        email_schema = safe_get(schema_org, "email")
        if email_schema:
            emails = sorted(set(emails) | {email_schema})
        phone_schema = safe_get(schema_org, "telephone")
        if phone_schema:
            phones = sorted(set(phones) | {phone_schema})

    # LinkedIn hints
    employee_range = None
    if linkedin_url:
        social.setdefault("linkedin", [])
        if linkedin_url not in social["linkedin"]:
            social["linkedin"].append(linkedin_url)
        ind_hint, emp_range = analyze_linkedin(linkedin_url)
        if ind_hint and not industry:
            industry = ind_hint
        if emp_range:
            employee_range = emp_range

    # Crunchbase from social
    crunchbase_url = None
    for link in social.get("crunchbase", []):
        crunchbase_url = link
        break

    # New: value prop, pain points, products
    value_prop = extract_value_proposition(soup, description)
    pain_points = extract_pain_points_from_soup(soup)
    if about_soup and len(pain_points) < 3:
        pain_points += [p for p in extract_pain_points_from_soup(about_soup) if p not in pain_points]
    products = analyze_products(website_url, soup, about_soup)

    profile = CompanyProfile(
        name=name,
        website=website_url,
        linkedin_url=linkedin_url,
        description=description,
        industry=industry,
        headquarters=headquarters,
        founding_year=founding_year,
        employee_range=employee_range,
        emails=emails,
        phones=phones,
        social_profiles=social,
        technologies=tech,
        logos=logos,
        crunchbase_url=crunchbase_url,
        schema_org=schema_org,
        value_proposition=value_prop,
        pain_points=pain_points,
        products=products,
    )
    return profile


def main():
    global REQUEST_TIMEOUT_SECS
    parser = argparse.ArgumentParser(description="Research a company from its website and LinkedIn URL.")
    parser.add_argument("--website", required=True, help="Company website URL (e.g. https://example.com)")
    parser.add_argument("--linkedin", required=False, default=None, help="LinkedIn company URL (optional)")
    parser.add_argument("--timeout", type=int, default=REQUEST_TIMEOUT_SECS, help="HTTP timeout seconds")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    REQUEST_TIMEOUT_SECS = max(5, int(args.timeout))

    website = normalize_url(args.website)
    linkedin = normalize_url(args.linkedin) if args.linkedin else None

    if not website:
        print("Error: invalid website URL", file=sys.stderr)
        sys.exit(2)

    try:
        profile = build_profile(website, linkedin)
        data = asdict(profile)
        if args.pretty:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            print(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
    except Exception as e:
        print(json.dumps({"error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()