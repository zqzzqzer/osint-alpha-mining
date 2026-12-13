"""Offline search plans, a public registry adapter and a point-in-time inbox."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import unicodedata
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from score_cases import nonempty, require, timestamp

ROUTES = {
    "clinical": (
        "招募 入组 中心 筛选 给药",
        "试验登记 招募状态 研究编号 site:chinadrugtrials.org.cn",
        "recruiting trial history site:clinicaltrials.gov",
        "暂停 延期 终止 未达终点 竞品",
        "授权 地区权益 里程碑",
        "原计划 入组目标 预计完成 预期"),
    "supply": (
        "交期 缺货 排产 报价 备货",
        "采购 中标 合同 交付 验收",
        "下游 库存 到货 终端销量",
        "取消 延期 去库存 检修 替代 降价",
        "供货关系 收入占比 产能",
        "历史价格 产量指引 交付计划"),
    "general": (
        "用户反馈 一线 变化",
        "公告 原文 数据",
        "客户 渠道 行业统计",
        "更正 否认 推迟 取消 替代",
        "权益 占比 合同",
        "此前指引 历史预测 一致预期"),
}
DISCLOSURE = {"CN": "cninfo.com.cn", "HK": "hkexnews.hk", "US": "sec.gov"}
LANES = ["discovery", "primary", "crosscheck", "counter", "mapping", "baseline"]


def plan(entity, aliases, track, market, before):
    terms = list(dict.fromkeys(x.strip() for x in [entity, *aliases] if x.strip()))
    require(terms and nonempty(entity), "entity required")
    if before:
        timestamp(before, "event-public-at")
    queries = []
    for lane, words in zip(LANES, ROUTES[track]):
        tokens = words.split()
        site = tokens.pop() if tokens[-1].startswith("site:") else ""
        if lane == "mapping" and market:
            site = "site:" + DISCLOSURE[market]
        for term in terms:
            phrase = " OR ".join(tokens)
            queries.append({"lane": lane, "query": f'"{term}" ({phrase}) {site}'.strip(),
                            "published_before_exclusive": before if lane == "baseline" else None,
                            "status": "planned"})
    return {"track": track, "market": market, "queries": queries}


def download(url, agent="OSINT-Alpha-Mining/2.0"):
    if sys.platform == "win32":
        # Use the Windows trust store without disabling certificate checks.
        import os
        curl = Path(os.environ["SystemRoot"]) / "System32" / "curl.exe"
        raw = subprocess.check_output([str(curl), "-q", "--fail", "--silent", "--show-error",
                                       "--user-agent", agent, "--max-time", "25", url], timeout=30)
    else:
        request = urllib.request.Request(url, headers={"User-Agent": agent})
        with urllib.request.urlopen(request, timeout=25) as r:
            raw = r.read()
    return raw


def filings(cik, limit):
    """Find filing links. Index metadata cannot verify a claim in the filing."""
    import os
    require(re.fullmatch(r"[0-9]{1,10}", cik), "expected a numeric CIK")
    require(1 <= limit <= 50, "limit must be 1..50")
    agent = os.environ.get("SEC_USER_AGENT", "")
    require("@" in agent and not any(ord(x) < 32 for x in agent),
            "set SEC_USER_AGENT to organization and contact email for SEC requests")
    url = "https://data.sec.gov/submissions/CIK" + cik.zfill(10) + ".json"
    body = json.loads(download(url, agent))
    require(int(body["cik"]) == int(cik), "CIK mismatch")
    recent = body["filings"]["recent"]
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    for i, acc in enumerate(recent["accessionNumber"][:limit]):
        require(re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", acc), "bad accession")
        link = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{acc}-index.html"
        rows.append({"id": acc, "kind": "source", "locator": link, "index_url": url,
                     "summary": f"{body['name']} {recent['form'][i]} {recent['filingDate'][i]}",
                     "root_source_id": acc, "independence_group_id": None,
                     "published_at": recent["filingDate"][i], "access": "index",
                     "first_seen_at": now, "retrieved_at": now, "available_at": now, "lane": "mapping"})
    return rows


def registry(nct):
    require(re.fullmatch(r"NCT[0-9]{8}", nct), "expected NCT followed by eight digits")
    url = "https://clinicaltrials.gov/api/v2/studies/" + nct
    raw = download(url)
    body = json.loads(raw)
    protocol = body["protocolSection"]
    identity, status = protocol["identificationModule"], protocol["statusModule"]
    require(identity["nctId"] == nct, "registry ID mismatch")
    at = datetime.now(timezone.utc).isoformat()
    fields = {"title": identity["briefTitle"], "overall_status": status["overallStatus"],
              "phase": protocol.get("designModule", {}).get("phases"),
              "has_results": body.get("hasResults"),
              "last_posted_date": status.get("lastUpdatePostDateStruct", {}).get("date")}
    digest = hashlib.sha256(raw).hexdigest()
    return [{"id": nct + "-" + digest[:12], "kind": "source", "locator": url,
             "summary": json.dumps(fields, ensure_ascii=False), "root_source_id": nct,
             "independence_group_id": None, "available_at": at, "first_seen_at": at,
             "retrieved_at": at, "published_at": fields["last_posted_date"],
             "access": "full", "lane": "primary", "sha256": digest}]


def inbox(rows, cutoff):
    """Keep original records. Identical wording is a review hint, never a root ID."""
    end = timestamp(cutoff, "as-of")
    require(isinstance(rows, list), "expected an array of evidence records")
    kept, excluded, ids, hints = [], [], set(), {}
    for row in rows:
        require(isinstance(row, dict), "expected an object")
        eid = row.get("id")
        require(nonempty(eid) and eid not in ids, "missing or duplicate evidence ID")
        ids.add(eid)
        require(row.get("lane") in LANES, f"{eid}: invalid lane")
        require(row.get("kind") == "source", f"{eid}: expected source")
        require(nonempty(row.get("locator")) and nonempty(row.get("summary")), f"{eid}: missing source")
        why = []
        if row.get("access") != "full":
            why.append("not_full")
        if not row.get("available_at") or not row.get("first_seen_at"):
            why.append("unknown_time")
        times = {}
        for field in ("available_at", "first_seen_at", "retrieved_at", "published_at"):
            value = row.get(field)
            if value is None:
                continue
            if field == "published_at" and isinstance(value, str) and re.fullmatch(r"\d{4}-\d\d-\d\d", value):
                if datetime.fromisoformat(value).date() > end.date():
                    why.append("future_publication")
                continue
            times[field] = timestamp(value, field)
            if times[field] > end:
                why.append("after_cutoff")
        if "available_at" in times and any(t > times["available_at"] for t in times.values()):
            why.append("availability_too_early")
        if why:
            excluded.append({"id": eid, "reasons": sorted(set(why))})
            continue
        kept.append(row)
        key = unicodedata.normalize("NFKC", row.get("excerpt") or row["summary"])
        hints.setdefault(" ".join(key.split()), []).append(eid)
    return {"as_of": cutoff, "received": len(rows), "evidence": kept, "excluded": excluded,
            "text_matches_to_review": [v for v in hints.values() if len(v) > 1],
            "eligible_by_lane": {lane: sum(r["lane"] == lane for r in kept) for lane in LANES}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    p = sub.add_parser("plan")
    p.add_argument("entity")
    p.add_argument("--alias", action="append", default=[])
    p.add_argument("--track", choices=ROUTES, default="general")
    p.add_argument("--market", choices=DISCLOSURE)
    p.add_argument("--event-public-at")
    r = sub.add_parser("registry")
    r.add_argument("nct")
    f = sub.add_parser("filings")
    f.add_argument("cik")
    f.add_argument("--limit", type=int, default=10)
    i = sub.add_parser("inbox")
    i.add_argument("input", type=Path)
    i.add_argument("--as-of", required=True)
    for command in (p, r, f, i):
        command.add_argument("--out", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "plan":
            output = plan(args.entity, args.alias, args.track, args.market, args.event_public_at)
        elif args.mode == "registry":
            output = registry(args.nct)
        elif args.mode == "filings":
            output = filings(args.cik, args.limit)
        else:
            output = inbox(json.loads(args.input.read_text(encoding="utf-8-sig")), args.as_of)
        data = json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False)
        if args.out:
            with args.out.open("x", encoding="utf8") as handle:
                handle.write(data + "\n")
        else:
            sys.stdout.reconfigure(encoding="utf8")
            print(data)
    except (ValueError, KeyError, IndexError, TypeError, OSError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
