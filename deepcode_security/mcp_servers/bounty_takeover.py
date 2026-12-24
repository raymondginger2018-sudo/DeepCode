"""bounty_takeover — 被动子域接管引擎 (takeover_recon)。

2026-11-04 从 bounty_mcp.py 拆分 (文件大小纪律; E1 core-stays-small: 引擎放边缘模块)。
内容: CNAME 后缀/签名表常量 + CT 双源枚举 + DNS 掉线分类 + HTTP 签名验证 + 后台 worker。
工具面 (bounty_takeover_scan / bounty_takeover_status) 仍在 bounty_mcp.py, 经参数注入
db_factory/now_fn 调用 worker — 本模块禁止 import bounty_mcp (防循环导入)。
keep in sync: _TAKEOVER_SUFFIXES / _TAKEOVER_SIGS 与 bounty_mcp.py 工具文档同步维护。
"""

import json
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import quote


# CNAME 目标后缀 → 可认领第三方服务（移植自 bounty/xai/resolve_dangle.py）
_TAKEOVER_SUFFIXES = (
    "github.io",
    "github.map.fastly.net",
    "amazonaws.com",
    "elasticbeanstalk.com",
    "cloudfront.net",
    "azurewebsites.net",
    "cloudapp.net",
    "cloudapp.azure.com",
    "azureedge.net",
    "blob.core.windows.net",
    "trafficmanager.net",
    "heroku.com",
    "herokussl.com",
    "fastly.net",
    "fastlylb.net",
    "myshopify.com",
    "shopify.com",
    "tumblr.com",
    "wordpress.com",
    "wpengine.com",
    "pantheon.io",
    "pantheonsite.io",
    "helpjuice.com",
    "helpscoutdocs.com",
    "statuspage.io",
    "readthedocs.io",
    "ghost.io",
    "cargo.site",
    "bitbucket.io",
    "surge.sh",
    "netlify.com",
    "netlify.app",
    "vercel.app",
    "now.sh",
    "digitaloceanspaces.com",
    "unbouncepages.com",
    "zendesk.com",
    "freshdesk.com",
    "webflow.io",
    "wixsite.com",
    "strikingly.com",
    "squarespace.com",
)

# 服务关键字 → 页面签名（大小写不敏感 body 匹配，移植自 bounty/xai/verify_takeover.py）
_TAKEOVER_SIGS: dict[str, list[str]] = {
    "github_pages": [
        "there isn't a github pages site here",
        "for root urls (like http://example.com/),",
    ],
    "s3": [
        "nosuchbucket",
        "the specified bucket does not exist",
        "the specified key does not exist",
    ],
    "heroku": ["no such app", "no such app by this name", "heroku | no such app"],
    "azure": ["microsoft azure", "404 - not found", "this web app has been moved"],
    "fastly": ["fastly error: unknown domain", "fastly error: unknown domain:"],
    "cloudfront": ["bad request", "error: the request could not be satisfied"],
    "shopify": [
        "sorry, this shop is currently unavailable",
        "this shop is unavailable",
    ],
    "pantheon": ["404 - file or directory not found", "unknown site", "pantheon.io"],
    "wordpress": ["do you want to register", "search for this domain"],
    "tumblr": ["there's nothing here", "whatever you were looking for"],
    "helpscout": ["no settings found for this company"],
    "statuspage": ["status page", "customize this page"],
    "netlify": ["not found - request id", "page not found"],
    "vercel": [
        "not_found",
        "the deployment could not be found",
        "deployment not found",
    ],
    "ghost": ["the thing you were looking for is no longer here", "ghost"],
    "bitbucket": ["repository not found", "bitbucket"],
    "digitalocean": ["nosuchbucket", "digitalocean"],
    "zendesk": ["this help center no longer exists", "this help center is no longer"],
    "webflow": ["this site is currently unavailable", "webflow"],
    "wix": ["this link appears to be broken", "cannot connect to internet"],
    "readthedocs": ["404: not found", "read the docs"],
    "strikingly": ["the site you're looking for", "strikingly"],
    "squarespace": ["the site you're looking for", "squarespace"],
}

# 运行中接管扫描：scan_id(=runs.id) -> 元信息（线程非子进程，重启后判 orphaned）
_TAKEOVER_RUNNING: dict[int, dict] = {}
_DNS_TLS = threading.local()
# 多解析器确认：NXDOMAIN/nodata 需至少两个独立解析器一致才判掉线；瞬态超时重试。
# 公开解析器仅用于二次确认，可在测试/内网环境 monkeypatch。
_PUBLIC_RESOLVERS: tuple[str, ...] = ("8.8.8.8", "1.1.1.1")
_DNS_BACKOFF = 0.2  # 秒；第 N 次重试等待 _DNS_BACKOFF * 2**N
_TAKEOVER_HOST_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$"
)
_TAKEOVER_UA = {"User-Agent": "Mozilla/5.0 (recon; passive-takeover)"}


def _ct_enum(domain: str) -> list[str]:
    """CT 双源被动枚举（crt.sh + certspotter，零登录），过滤到目标后缀，附 apex+www。"""
    import requests

    hosts: set[str] = set()

    def norm(name: str) -> list[str]:
        out = []
        for part in re.split(r"[\n\r]+", name or ""):
            h = part.strip().lower().rstrip(".").lstrip("*.")
            if (
                h
                and _TAKEOVER_HOST_RE.match(h)
                and (h == domain or h.endswith("." + domain))
            ):
                out.append(h)
        return out

    try:
        url = f"https://crt.sh/?q=%25.{quote(domain)}&output=json"
        r = requests.get(url, headers=_TAKEOVER_UA, timeout=60)
        if r.status_code == 200 and r.text.strip().startswith("["):
            for row in json.loads(r.text):
                hosts.update(norm(row.get("name_value", "")))
    except Exception:  # noqa: BLE001 — 任一 CT 源失败不阻断被动枚举
        pass
    try:
        url = (
            "https://api.certspotter.com/v1/issuances"
            f"?domain={quote(domain)}&include_subdomains=true&expand=dns_names"
        )
        r = requests.get(url, headers=_TAKEOVER_UA, timeout=30)
        if r.status_code == 200:
            for row in r.json():
                for n in row.get("dns_names", []):
                    hosts.update(norm(n))
    except Exception:  # noqa: BLE001
        pass
    hosts.add(domain)
    hosts.add("www." + domain)
    return sorted(hosts)


def _get_resolver(nameservers: tuple[str, ...] | None):
    """Thread-local resolver cache; ``None`` = system resolver."""
    import dns.resolver

    cache = getattr(_DNS_TLS, "resolvers", None)
    if cache is None:
        cache = {}
        _DNS_TLS.resolvers = cache
    key = tuple(nameservers) if nameservers else None
    r = cache.get(key)
    if r is None:
        if key:
            r = dns.resolver.Resolver(configure=False)
            r.nameservers = list(key)
        else:
            r = dns.resolver.Resolver()
        r.lifetime = 3.5
        r.timeout = 3.0
        cache[key] = r
    return r


def _dns_query(
    name: str, rdtype: str, nameservers: tuple[str, ...] | None = None
) -> tuple[str, list[str]]:
    """Single resolver query → (status, values).

    status ∈ ok / nodata / nxdomain / timeout / error.  Transient failures are
    reported distinctly from negative answers (the old code collapsed both to
    ``[]`` which made DNS jitter look like a dangling CNAME).
    """
    import dns.exception
    import dns.resolver

    r = _get_resolver(nameservers)
    try:
        ans = r.resolve(name, rdtype, raise_on_no_answer=False)
        if ans is None or ans.rrset is None:
            return "nodata", []
        values = [str(rr).rstrip(".").lower() for rr in ans]
        return ("ok", values) if values else ("nodata", [])
    except dns.resolver.NXDOMAIN:
        return "nxdomain", []
    except dns.resolver.NoAnswer:
        return "nodata", []
    except (dns.resolver.NoNameservers, dns.exception.Timeout):
        return "timeout", []
    except Exception:  # noqa: BLE001
        return "error", []


def _resolve_robust(name: str, rdtype: str) -> tuple[str, list[str]]:
    """Multi-resolver resolution with retry/backoff and negative confirmation.

    - positive answer ("ok") from any resolver wins;
    - a negative answer ("nxdomain"/"nodata") must be confirmed by at least one
      independent public resolver before it is accepted; otherwise it degrades
      to "unconfirmed_negative" (never treated as dangling);
    - transient errors ("timeout"/"error") are retried against public resolvers;
      if nothing definitive is learned the result stays transient.
    """
    system_status, system_vals = _dns_query(name, rdtype, None)
    if system_status == "ok":
        return "ok", system_vals
    negatives: list[str] = []
    if system_status in ("nxdomain", "nodata"):
        negatives.append(system_status)
    transient_seen = system_status in ("timeout", "error")
    for idx, ns in enumerate(_PUBLIC_RESOLVERS):
        if len(negatives) >= 2:
            break
        if _DNS_BACKOFF > 0:
            time.sleep(_DNS_BACKOFF * (2**idx))
        status, vals = _dns_query(name, rdtype, (ns,))
        if status == "ok":
            return "ok", vals
        if status in ("nxdomain", "nodata"):
            negatives.append(status)
        elif status in ("timeout", "error"):
            transient_seen = True
    if len(negatives) >= 2:
        return ("nxdomain" if "nxdomain" in negatives else "nodata"), []
    if negatives:
        return "unconfirmed_negative", []
    if transient_seen or system_status in ("timeout", "error"):
        return ("timeout" if system_status == "timeout" else "error"), []
    return "error", []


def _dns_classify(host: str) -> dict:
    """CNAME 链走查 + 掉线分类（ALIVE/DANGLING_SERVICE/DANGLING_NXDOMAIN/DEAD/UNKNOWN_DNS_ERROR）。

    DANGLING_* 只在负向结果经多解析器确认后给出；任何瞬态 DNS 错误（超时、
    SERVFAIL、未确认的负向结果）一律归为 UNKNOWN_DNS_ERROR，避免 DNS 抖动
    造成假阳性（见 retro 教训）。
    """
    chain: list[str] = []
    cur = host
    nxdomain = False
    transient = False
    dns_status: dict[str, str] = {}
    for _ in range(8):
        status, cn = _resolve_robust(cur, "CNAME")
        dns_status["cname"] = status
        if status == "ok" and cn:
            nxt = cn[0]
            chain.append(nxt)
            cur = nxt
            continue
        if status == "nxdomain":
            nxdomain = True
        elif status in ("timeout", "error", "unconfirmed_negative"):
            transient = True
        break

    addrs: list[str] = []
    a_status, a_vals = _resolve_robust(cur, "A")
    dns_status["a"] = a_status
    if a_status == "ok":
        addrs.extend(a_vals)
    else:
        if a_status == "nxdomain":
            nxdomain = True
        elif a_status in ("timeout", "error", "unconfirmed_negative"):
            transient = True
        # Only spend a AAAA lookup when A gave nothing useful.
        aaaa_status, aaaa_vals = _resolve_robust(cur, "AAAA")
        dns_status["aaaa"] = aaaa_status
        if aaaa_status == "ok":
            addrs.extend(aaaa_vals)
        elif aaaa_status == "nxdomain":
            nxdomain = True
        elif aaaa_status in ("timeout", "error", "unconfirmed_negative"):
            transient = True

    suffix_hit = None
    for target in chain or [cur]:
        for suf in _TAKEOVER_SUFFIXES:
            if target == suf or target.endswith("." + suf):
                suffix_hit = target
                break
        if suffix_hit:
            break

    if transient:
        cls = "UNKNOWN_DNS_ERROR"
    elif suffix_hit and (nxdomain or not addrs):
        cls = "DANGLING_SERVICE"
    elif nxdomain and chain:
        cls = "DANGLING_NXDOMAIN"
    elif addrs:
        cls = "ALIVE"
    else:
        cls = "DEAD"
    return {
        "host": host,
        "cname_chain": chain,
        "addrs": addrs,
        "classification": cls,
        "service_target": suffix_hit,
        "transient_error": transient,
        "dns_status": dns_status,
    }


def _http_probe(host: str) -> dict:
    """对掉线候选做 GET/HEAD 签名验证（https+http，TLS 校验按设计关闭）。"""
    import requests

    row: dict = {"host": host, "http": {}, "sigs": []}
    for scheme in ("https", "http"):
        try:
            resp = requests.get(
                f"{scheme}://{host}/",
                headers=_TAKEOVER_UA,
                timeout=12,
                allow_redirects=True,
            )
            body = resp.text[:8192].lower()
            found = [
                name
                for name, kws in _TAKEOVER_SIGS.items()
                if any(k in body for k in kws)
            ]
            row["http"][scheme] = {
                "status": resp.status_code,
                "final_url": resp.url,
                "server": resp.headers.get("Server", ""),
            }
            if found:
                row["sigs"] = sorted(set(row["sigs"]) | set(found))
        except Exception as e:  # noqa: BLE001
            row["http"][scheme] = {"error": f"{type(e).__name__}: {e}"[:160]}
    return row


def _timeout_summary(
    *, cancelled_at: str, hosts: list[str], results: list[dict], dangling: list[dict]
) -> dict:
    counts: dict[str, int] = {}
    for row in results:
        cls = str(row.get("classification") or "UNKNOWN")
        counts[cls] = counts.get(cls, 0) + 1
    return {
        "stage": "takeover_passive",
        "status": "timeout",
        "cancelled": True,
        "cancelled_at": cancelled_at,
        "enum_hosts": len(hosts),
        "partial_dns_rows": len(results),
        "class_counts": counts,
        "dangling": len(dangling),
        "note": "timed out and cancelled; partial artifacts may be incomplete",
    }


def takeover_worker(
    scan_id: int,
    domain: str,
    adir: Path,
    db_factory: Callable[[], sqlite3.Connection],
    now_fn: Callable[[], str],
    cancel_event: threading.Event | None = None,
) -> None:
    """后台线程：CT 枚举 → DNS 分类 → 掉线候选 HTTP 验证，写产物 + 回写 runs 行。

    ``cancel_event`` is set by ``bounty_takeover_status`` when the caller's
    timeout elapses; the worker stops scheduling new lookups, cancels pending
    futures, and records a timeout summary instead of overwriting the run as
    a completed scan.
    """
    cancel = cancel_event or threading.Event()
    status = "ok"
    summary: dict = {}
    hosts: list[str] = []
    results: list[dict] = []
    http_rows: list[dict] = []
    dangling: list[dict] = []
    cancelled_at = ""
    try:
        if cancel.is_set():
            cancelled_at = "start"
        else:
            hosts = _ct_enum(domain)
        if not cancelled_at and cancel.is_set():
            cancelled_at = "ct_enum"
        if not cancelled_at:
            ex = ThreadPoolExecutor(max_workers=32)
            futs = {ex.submit(_dns_classify, h): h for h in hosts}
            try:
                for fut in as_completed(futs):
                    if cancel.is_set():
                        cancelled_at = "dns"
                        for pending in futs:
                            pending.cancel()
                        break
                    try:
                        results.append(fut.result())
                    except Exception as e:  # noqa: BLE001
                        results.append(
                            {
                                "host": futs[fut],
                                "classification": f"ERROR:{type(e).__name__}",
                                "cname_chain": [],
                                "addrs": [],
                                "service_target": None,
                            }
                        )
            finally:
                ex.shutdown(wait=False, cancel_futures=True)
        if not cancelled_at and cancel.is_set():
            cancelled_at = "dns"
        dangling = [
            r
            for r in results
            if r.get("classification") in ("DANGLING_SERVICE", "DANGLING_NXDOMAIN")
        ]
        if not cancelled_at:
            ex = ThreadPoolExecutor(max_workers=16)
            futs = {ex.submit(_http_probe, r["host"]): r for r in dangling}
            try:
                for fut in as_completed(futs):
                    if cancel.is_set():
                        cancelled_at = "http"
                        for pending in futs:
                            pending.cancel()
                        break
                    http_rows.append(fut.result())
            finally:
                ex.shutdown(wait=False, cancel_futures=True)
        if not cancelled_at and cancel.is_set():
            cancelled_at = "http"
        if cancel.is_set() and not cancelled_at:
            cancelled_at = "finalize"

        # Persist whatever was collected, even on timeout, so debugging sees
        # where the scan stopped (without claiming completion).
        try:
            (adir / "takeover_dns.jsonl").write_text(
                "\n".join(
                    json.dumps(r) for r in results if r.get("classification") != "DEAD"
                )
                + "\n",
                encoding="utf-8",
            )
            (adir / "takeover_http.jsonl").write_text(
                "\n".join(json.dumps(r) for r in http_rows) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        if cancelled_at:
            status = "timeout"
            summary = _timeout_summary(
                cancelled_at=cancelled_at,
                hosts=hosts,
                results=results,
                dangling=dangling,
            )
        else:
            counts: dict[str, int] = {}
            for r in results:
                counts[r["classification"]] = counts.get(r["classification"], 0) + 1
            hits = [r for r in http_rows if r["sigs"]]
            summary = {
                "stage": "takeover_passive",
                "status": "ok",
                "enum_hosts": len(hosts),
                "class_counts": counts,
                "dangling": len(dangling),
                "sig_hits": len(hits),
                "hits": [
                    {"host": r["host"], "sigs": r["sigs"]}
                    for r in sorted(hits, key=lambda x: x["host"])
                ],
                "artifact": str(adir),
                "note": "passive only (GET/HEAD, no login); proof-of-takeover/claim is a separate user-approved action",
            }
    except Exception as e:  # noqa: BLE001
        status = "error"
        summary = {
            "stage": "takeover_passive",
            "status": "error",
            "error": f"{type(e).__name__}: {e}",
        }
    try:
        with db_factory() as conn:
            conn.execute(
                "UPDATE runs SET status=?, summary=?, finished_at=? WHERE id=?",
                (status, json.dumps(summary, ensure_ascii=False), now_fn(), scan_id),
            )
    finally:
        _TAKEOVER_RUNNING.pop(scan_id, None)
