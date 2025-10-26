import os
from typing import List, Optional
from fastapi import FastAPI, Query, HTTPException, Header
from fastapi.responses import JSONResponse
from dotenv import load_dotenv
import httpx
from cachetools import TTLCache

load_dotenv()

NCBI_API_KEY = os.getenv("NCBI_API_KEY", "")
BACKEND_API_KEY = os.getenv("BACKEND_API_KEY", "")

def enforce_api_key(x_api_key: Optional[str]):
    if not BACKEND_API_KEY:
        return
    if x_api_key != BACKEND_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key.")

app = FastAPI(title="Prime Evolve PubMed Backend", version="1.0.0")

search_cache = TTLCache(maxsize=512, ttl=600)   # 10 min
item_cache   = TTLCache(maxsize=1024, ttl=3600) # 60 min

BASE_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
PUBMED_BASE = "https://pubmed.ncbi.nlm.nih.gov"
DOI_BASE    = "https://doi.org"

def params_with_key(extra: dict):
    p = dict(extra)
    if NCBI_API_KEY:
        p["api_key"] = NCBI_API_KEY
    return p

async def doi_resolves(doi: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.head(f"{DOI_BASE}/{doi}", follow_redirects=True)
            return 200 <= r.status_code < 400
    except Exception:
        return False

async def fetch_details(pmids: List[str]) -> List[dict]:
    if not pmids:
        return []
    esum_params = params_with_key({"db":"pubmed","retmode":"json","id":",".join(pmids)})
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{BASE_EUTILS}/esummary.fcgi", params=esum_params)
        r.raise_for_status()
        data = r.json()

    result = []
    uid_map = data.get("result", {})
    for pmid in pmids:
        meta = uid_map.get(pmid, {})
        if not meta:
            continue
        doi = ""
        for a in meta.get("articleids", []):
            if a.get("idtype") == "doi":
                doi = a.get("value", "")
                break
        item = {
            "pmid": pmid,
            "title": meta.get("title", ""),
            "journal": meta.get("fulljournalname", ""),
            "year": meta.get("pubdate", "").split(" ")[0],
            "publication_types": meta.get("pubtype", []),
            "authors": [a.get("name") for a in meta.get("authors", []) if a.get("name")],
            "doi": doi,
            "link": f"{PUBMED_BASE}/{pmid}/",
            "abstract": ""
        }
        result.append(item)

    efetch_params = params_with_key({"db":"pubmed","retmode":"xml","id":",".join(pmids)})
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{BASE_EUTILS}/efetch.fcgi", params=efetch_params)
        r.raise_for_status()
        xml = r.text

    import re
    articles = re.split(r"</PubmedArticle>", xml)
    abstracts = {}
    for art in articles:
        m_id = re.search(r"<PMID[^>]*>(\d+)</PMID>", art)
        if not m_id:
            continue
        _pmid = m_id.group(1)
        texts = re.findall(r"<AbstractText[^>]*>(.*?)</AbstractText>", art, flags=re.S)
        cleaned = " ".join(re.sub(r"<[^>]+>","", t).strip() for t in texts).strip()
        abstracts[_pmid] = cleaned

    for item in result:
        if item["pmid"] in abstracts:
            item["abstract"] = abstracts[item["pmid"]][:3000]
    return result

def build_query(q: str, humans: bool, english: bool, age: Optional[str], reviews: bool) -> str:
    parts = [q]
    if humans:
        parts.append("humans[MeSH Terms]")
    if english:
        parts.append("english[Language]")
    if age:
        age_map = {
            "youth": '(adolescent[MeSH Terms] OR adolescent[Title/Abstract] OR "high school"[Title/Abstract])',
            "adult": '(adult[MeSH Terms] OR adult[Title/Abstract])',
            "older": '(aged[MeSH Terms] OR older[Title/Abstract] OR elderly[Title/Abstract])'
        }
        if age in age_map:
            parts.append(age_map[age])
    if not reviews:
        parts.append("NOT review[Publication Type]")
    return " AND ".join(parts)

@app.get("/search")
async def search(
    q: str,
    max_results: int = Query(10, ge=1, le=50),
    humans: bool = True,
    english: bool = True,
    age: Optional[str] = Query(None, regex="^(youth|adult|older)$"),
    allow_reviews: bool = False,
    require_doi: bool = False,
    x_api_key: Optional[str] = Header(None)
):
    enforce_api_key(x_api_key)
    key = (q, max_results, humans, english, age, allow_reviews, require_doi)
    if key in search_cache:
        return search_cache[key]
    term = build_query(q, humans, english, age, reviews=allow_reviews)
    eparams = params_with_key({"db":"pubmed","retmode":"json","term":term,"retmax":max_results,"sort":"most+recent"})
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{BASE_EUTILS}/esearch.fcgi", params=eparams)
        r.raise_for_status()
        data = r.json()
    idlist = data.get("esearchresult", {}).get("idlist", [])
    details = await fetch_details(idlist)
    if require_doi:
        filtered = []
        for d in details:
            if d.get("doi") and await doi_resolves(d["doi"]):
                filtered.append(d)
        details = filtered
    resp = {"query": q, "count": len(details), "items": details}
    search_cache[key] = resp
    return JSONResponse(resp)

@app.get("/pmid/{pmid}")
async def get_by_pmid(pmid: str, x_api_key: Optional[str] = Header(None)):
    enforce_api_key(x_api_key)
    if pmid in item_cache:
        return item_cache[pmid]
    items = await fetch_details([pmid])
    if not items:
        raise HTTPException(status_code=404, detail="PMID not found")
    item_cache[pmid] = items[0]
    return JSONResponse(items[0])

@app.get("/validate")
async def validate(pmid: Optional[str] = None, doi: Optional[str] = None, x_api_key: Optional[str] = Header(None)):
    enforce_api_key(x_api_key)
    out = {"pmid": pmid, "doi": doi, "pmid_ok": False, "doi_ok": False, "link": None}
    async with httpx.AsyncClient(timeout=10) as client:
        if pmid:
            r = await client.get(f"{PUBMED_BASE}/{pmid}/")
            out["pmid_ok"] = (r.status_code == 200 and "Page not found" not in r.text)
            if out["pmid_ok"]:
                out["link"] = f"{PUBMED_BASE}/{pmid}/"
        if doi:
            out["doi_ok"] = await doi_resolves(doi)
    return JSONResponse(out)

