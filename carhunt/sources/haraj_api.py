"""Haraj's public GraphQL API: the same calls the haraj.com.sa frontend makes.

search   server-side price band, city and post-date filters, paginated, so we get every
         matching ad instead of only the newest ~20 that the HTML search page embeds.
comments the comment thread of one ad (buyers ask "how much?", sellers answer).

Reads only: no login, no tokens. Request delays come from config like the other sources.
"""
from __future__ import annotations

import re
import time

import requests

URL = "https://graphql.haraj.com.sa/"
HEADERS = {"Content-Type": "application/json", "Accept-Language": "ar",
           "User-Agent": "Mozilla/5.0 (personal car search)",
           "Origin": "https://haraj.com.sa", "Referer": "https://haraj.com.sa/"}

POST_FIELDS = """
  id title postDate updateDate authorUsername URL bodyTEXT city geoCity geoNeighborhood
  tags commentCount
  price { formattedPrice inputPrice }
  carInfo { sellOrWaiver is4DW model mileage fuel gear condition carOrRelated Bank }
"""
SEARCH_Q = """
query Search($search: String!, $cities: [String], $page: Int, $afterPostDate: Int,
             $priceRange: PriceRange, $hideShowRooms: Boolean) {
  search(search: $search, cities: $cities, page: $page, afterPostDate: $afterPostDate,
         priceRange: $priceRange, hideShowRooms: $hideShowRooms) {
    items { %s }
    pageInfo { hasNextPage }
  }
}""" % POST_FIELDS
COMMENTS_Q = """
query Comments($postId: Int!, $page: Int, $oldestFirst: Boolean) {
  comments(postId: $postId, page: $page, oldestFirst: $oldestFirst) {
    items { id authorUsername body status seqId date isReply replyToCommentId }
    pageInfo { hasNextPage }
  }
}"""
# placeholders Haraj puts where a reply was deleted or is only visible to the seller
_HIDDEN = re.compile(r"الرد محذوف|رد خاص")


class HarajApiError(RuntimeError):
    pass


def _post(name: str, query: str, variables: dict, delay: float) -> dict:
    time.sleep(delay)
    try:
        r = requests.post(f"{URL}?queryName={name}", json={"query": query, "variables": variables},
                          headers=HEADERS, timeout=30)
        body = r.content.decode("utf-8", errors="replace")
        if r.status_code != 200:
            raise HarajApiError(f"HTTP {r.status_code}: {body[:200]}")
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        raise HarajApiError(str(e)) from e
    if data.get("errors"):
        raise HarajApiError(str(data["errors"])[:300])
    return data["data"]


def search(keyword: str, city: str | None, price_min: int, price_max: int, after_post_date: int,
           delay: float, max_pages: int = 5, hide_showrooms: bool = False) -> list[dict]:
    """All matching raw posts (pages until exhausted or max_pages)."""
    out: list[dict] = []
    for page in range(max_pages):
        v = {"search": keyword, "page": page, "afterPostDate": after_post_date}
        if price_min is not None:                 # None = no price filter (also returns unpriced ads)
            v["priceRange"] = {"min": price_min, "max": price_max}
        if city:                                  # city=None -> all of KSA
            v["cities"] = [city]
        if hide_showrooms:
            v["hideShowRooms"] = True
        res = _post("Search", SEARCH_Q, v, delay)["search"]
        out.extend(res.get("items") or [])
        if not (res.get("pageInfo") or {}).get("hasNextPage"):
            break
    return out


def comments(post_id: int, delay: float, max_pages: int = 3) -> list[dict]:
    """Visible comments, oldest first: {id, user, body, date, is_reply}. Deleted/private ones are dropped."""
    out: list[dict] = []
    for page in range(max_pages):
        res = _post("comments", COMMENTS_Q, {"postId": int(post_id), "page": page, "oldestFirst": True},
                    delay)["comments"]
        for c in res.get("items") or []:
            if c.get("body") and not _HIDDEN.search(c["body"]):
                out.append({"id": c["id"], "user": c.get("authorUsername"), "body": c["body"],
                            "date": c.get("date"), "is_reply": bool(c.get("isReply"))})
        if not (res.get("pageInfo") or {}).get("hasNextPage"):
            break
    return out


_BODY = re.compile(r'bodyTEXT\\",\\"(.*?)\\",\\"bodyHTML', re.S)


_SOLD = re.compile(r"تم\s*البيع|تم\s*بيع|مباع|تم\s*الاغلاق|تم\s*الإغلاق")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)


def page_is_live(html: str) -> bool | None:
    """Is the ad still for sale? Haraj keeps serving the page (HTTP 200, cached title) after an ad is taken down, but
    the ad body is blank; and sellers who sell edit "تم البيع" into the title. None when the page has no body field."""
    m = _BODY.search(html)
    if m is None:
        return None
    t = _TITLE.search(html)
    if t and _SOLD.search(t.group(1)):
        return False
    return bool(m.group(1).strip()) and not _SOLD.search(m.group(1)[:200])


def ad_is_live(post_id: int | str, delay: float) -> bool | None:
    time.sleep(delay)
    try:
        r = requests.get(f"https://haraj.com.sa/{int(post_id)}/", headers={"User-Agent": HEADERS["User-Agent"]},
                         timeout=30)
    except requests.RequestException:
        return None
    return page_is_live(r.content.decode("utf-8", errors="replace")) if r.status_code == 200 else None
