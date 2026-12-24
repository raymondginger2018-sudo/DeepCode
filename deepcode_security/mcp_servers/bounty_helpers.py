"""Pure bounty target-key normalization helpers."""

from __future__ import annotations

import re


def _clean_domain(raw: str) -> str:
    """边缘规整：只收裸域名/IPv4，拒绝 scheme/路径/凭据（§6 动态边界）。"""
    d = (raw or "").strip().lower()
    d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)  # 去 scheme
    d = d.split("/")[0].split("@")[-1]  # 去路径与凭据
    d = d.split(":")[0]  # 去端口
    if not d or not re.fullmatch(r"[a-z0-9.-]+", d) or ".." in d:
        raise ValueError(f"invalid domain: {raw!r} (expect bare domain or IPv4)")
    return d


def _slug(domain: str) -> str:
    return re.sub(r"[^a-z0-9.-]+", "_", domain)


def _looks_like_repo(s: str) -> bool:
    """启发式：含 scheme / git@ / 多于一个斜杠 => repo 候选（域名不含斜杠）。"""
    s = (s or "").strip()
    return bool(
        re.match(r"^(https?|git|ssh)://", s) or s.startswith("git@") or "/" in s
    )


def _clean_repo(raw: str) -> str:
    """边缘规整 OSS 代码库标识为 host/org/repo（保留 org/repo 大小写，host 小写）。

    接受 https://github.com/org/repo(.git) / git@github.com:org/repo.git / host/org/repo。
    存为台账 domain 列的自然键（repo 与域名不冲突，因 repo 含斜杠）。
    """
    s = (raw or "").strip()
    if not s:
        raise ValueError("empty repo")
    m = re.match(r"^git@([^:]+):(.+?)(\.git)?$", s)
    if m:
        host, path = m.group(1), m.group(2)
    else:
        s2 = re.sub(r"^(https?|git|ssh)://", "", s)
        s2 = re.sub(r"\.git$", "", s2).strip("/")
        if "/" not in s2:
            raise ValueError(
                f"invalid repo {raw!r} (expect host/org/repo or a git URL)"
            )
        host, path = s2.split("/", 1)
    host, path = host.strip().lower(), path.strip().strip("/")
    if not host or not path or not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError(f"invalid repo {raw!r} (bad host)")
    if not re.fullmatch(r"[A-Za-z0-9._\-]+(/[A-Za-z0-9._\-]+)*", path) or ".." in path:
        raise ValueError(f"invalid repo {raw!r} (bad org/repo path)")
    return f"{host}/{path}"
