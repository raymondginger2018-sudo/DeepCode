#!/usr/bin/env python3
"""deepcode-repair 沉淀三件套门 (P1-3, land_check Gate 7).

deepcode-repair 的铁律是「修完必须当天沉淀」, 三件套缺一不可:

  1. reference.md 有**新增**案例行 (worktree 有而 HEAD 没有的 `| YYYY-MM-DD |` 行);
  2. SKILL.md 版本 **+0.1**, 且 version_history_note 里真有该版本的条目
     (yaml.safe_load 通过不等于值完整 —— 见 2.9.18 的裸标量截断教训,
     所以这里做**内容断言**: 正则要求 `<version> =` 出现在 note 里);
  3. **多副本不分裂**: 该 skill 在几个 home 里存在 (`.deepcode` 主本 +
     `.claude` + `~/.dsh`), 凡存在的副本 SKILL.md/reference.md 必须与主本
     sha256 一致。只有主本、没有镜像 → [INFO] 不算失败 (deepcode-repair
     目前就只在 .deepcode); 有镜像但内容不同 → 副本分裂, FAIL。

触发条件: `git diff HEAD` 里 deepcode-repair 的 SKILL.md / reference.md
有改动 (staged 或 unstaged 都算)。没改动 → `[skip]` + exit 0 (land_check
把它记成 SKIP, 不冒充 PASS —— 模式 28: 未跑的门不许记成通过)。

Exit codes: 0 = 通过 (含 skip); 1 = 三件套有缺; 2 = 用法/git 错误。

    python scripts/check_repair_sediment.py
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:  # 无 PyYAML 时退化到正则解析 frontmatter, 不直接崩
    yaml = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
SKILL_NAME = "deepcode-repair"
# git pathspec / HEAD: 路径一律正斜杠 (Windows 的 str(Path) 是反斜杠, git 的
# pathspec 与 `HEAD:<path>` 契约是 posix 风格 —— 混用会静默查不到文件)。
SKILL_GIT_PREFIX = f".deepcode/skills/{SKILL_NAME}"
PRIMARY = ROOT / ".deepcode" / "skills" / SKILL_NAME
MIRRORS = (
    ROOT / ".claude" / "skills" / SKILL_NAME,
    Path.home() / ".dsh" / "skills" / SKILL_NAME,
)
TRACKED_FILES = ("SKILL.md", "reference.md")
ROW_RE = re.compile(r"^\|\s*(\d{4}-\d{2}-\d{2})\s*\|", re.MULTILINE)


def _git(*args: str) -> tuple[int, str]:
    """Run git in ROOT. Returns (rc, stdout). Never raises on git absence."""
    proc = subprocess.run(
        ["git", "-C", str(ROOT), "-c", f"safe.directory={ROOT}", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout or ""


def _changed_vs_head() -> list[str] | None:
    """Paths under the skill dir changed vs HEAD (staged + unstaged).

    None = git unusable (caller must [skip], not guess).
    """
    rc, out = _git("diff", "--name-only", "HEAD", "--", SKILL_GIT_PREFIX)
    if rc != 0:
        return None
    changed = [p for p in out.splitlines() if p.strip()]
    rc, untracked = _git(
        "ls-files", "--others", "--exclude-standard", "--", SKILL_GIT_PREFIX
    )
    if rc != 0:
        return None
    changed += [p for p in untracked.splitlines() if p.strip()]
    return sorted(set(changed))


def _head_text(rel: str) -> str | None:
    rc, out = _git("show", f"HEAD:{SKILL_GIT_PREFIX}/{rel}")
    return out if rc == 0 else None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _frontmatter(text: str) -> dict:
    """Parse leading YAML frontmatter. Returns {} when unusable."""
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    block = text[3:end]
    if yaml is None:
        m = re.search(r"^version:\s*(\S+)", block, re.MULTILINE)
        return {"version": m.group(1)} if m else {}
    try:
        data = yaml.safe_load(block)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — safe_load 失败降级正则提取
        return {}


def _rows(text: str) -> list[str]:
    """Return the date cell of every `| YYYY-MM-DD |...` table row."""
    return [m.group(1) for m in ROW_RE.finditer(text)]


def _row_lines(text: str) -> list[str]:
    """Full normalized case rows; lets same-day cases be distinct rows."""
    return [line.strip() for line in text.splitlines() if ROW_RE.match(line)]


def _fail(msg: str) -> None:
    print(f"[FAIL] {msg}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass

    changed = _changed_vs_head()
    if changed is None:
        print("[skip] git 不可用 — 沉淀三件套无法核对 (nothing verified)")
        return 0
    if not changed:
        print(f"[skip] {SKILL_NAME} 未改动 — 无须沉淀 (nothing verified)")
        return 0

    failures = 0
    print(f"==> {SKILL_NAME} 沉淀三件套 ({len(changed)} 个文件相对 HEAD 有改动)")

    ref_now_path = PRIMARY / "reference.md"
    skill_now_path = PRIMARY / "SKILL.md"
    if not ref_now_path.is_file() or not skill_now_path.is_file():
        _fail(f"主本缺文件: {ref_now_path.is_file()=} {skill_now_path.is_file()=}")
        return 1

    ref_now = ref_now_path.read_text(encoding="utf-8", errors="replace")
    skill_now = skill_now_path.read_text(encoding="utf-8", errors="replace")
    ref_head = _head_text("reference.md")
    skill_head = _head_text("SKILL.md")

    # --- 1) reference.md 新案例行 ---------------------------------------
    now_lines = _row_lines(ref_now)
    head_lines = set(_row_lines(ref_head)) if ref_head is not None else set()
    new_lines = [line for line in now_lines if line not in head_lines]
    new_rows = [ROW_RE.match(line).group(1) for line in new_lines]
    if not new_rows:
        failures += 1
        _fail(
            "1) reference.md 没有新增案例行 "
            f"(worktree {len(now_lines)} 行, HEAD {len(head_lines)} 行 — 沉淀要求 "
            "每次改动追加 `| YYYY-MM-DD |` 案例行)"
        )
    else:
        newest = max(new_rows)
        note = "" if newest == _today() else f" (最新新增行 {newest} != 今天)"
        print(
            f"[PASS] 1) reference.md 新增案例行 {len(new_rows)} 条, 最新 {newest}{note}"
        )

    # --- 2) SKILL.md 版本 +0.1 + history note 内容断言 --------------------
    fm_now = _frontmatter(skill_now)
    ver_now = fm_now.get("version")
    fm_head = _frontmatter(skill_head) if skill_head is not None else None
    ver_head = fm_head.get("version") if fm_head else None
    if ver_now is None:
        failures += 1
        _fail(
            "2) SKILL.md frontmatter 解析不出 version (YAML 坏了? safe_load 之外再查)"
        )
    elif ver_head is not None and ver_now == ver_head:
        failures += 1
        _fail(f"2) SKILL.md 版本未 +0.1: HEAD={ver_head} worktree={ver_now}")
    else:
        note_text = str(fm_now.get("version_history_note") or "")
        # 内容断言 (2.9.18): safe_load 成功 ≠ 值完整, 必须看到该版本的条目。
        has_entry = bool(
            re.search(
                rf"(^|[\s;]){re.escape(str(ver_now))}\s*=", note_text, re.MULTILINE
            )
        )
        if not note_text.strip():
            failures += 1
            _fail(f"2) version_history_note 为空 (版本 {ver_now} 无沉淀记录)")
        elif not has_entry:
            failures += 1
            _fail(
                f"2) version_history_note 里没有 `{ver_now} =` 条目 (版本 +0.1 未记原因)"
            )
        else:
            print(
                f"[PASS] 2) 版本 {ver_head or '(新文件)'} → {ver_now}, "
                "version_history_note 含该版本条目"
            )

    # --- 3) 多副本不分裂 --------------------------------------------------
    homes = [PRIMARY, *MIRRORS]
    existing = [h for h in homes if h.is_dir()]
    if len(existing) == 1:
        print("[INFO] 3) 副本同步: 只有 .deepcode 主本, 无镜像可对账 (不判失败)")
    else:
        split = False
        for fname in TRACKED_FILES:
            base = PRIMARY / fname
            if not base.is_file():
                continue
            base_sha = _sha256(base)
            for home in existing[1:]:
                mirror = home / fname
                if not mirror.is_file():
                    split = True
                    _fail(f"3) 副本缺文件: {mirror} (主本有 {fname})")
                elif _sha256(mirror) != base_sha:
                    split = True
                    _fail(f"3) 副本分裂: {mirror} sha256 != 主本 {fname}")
        if split:
            failures += 1
        else:
            names = ", ".join(
                str(h.relative_to(ROOT)) if str(h).startswith(str(ROOT)) else str(h)
                for h in existing
            )
            print(f"[PASS] 3) 副本同步: {len(existing)} 份一致 ({names})")

    if failures:
        print(
            f"[X] 沉淀三件套缺 {failures} 项 — 先补 reference.md 案例行 / "
            "SKILL.md 版本 +0.1 / 副本同步, 再落地 (land first, PR second)"
        )
        return 1
    print("\n[OK] 沉淀三件套齐备")
    return 0


def _today() -> str:
    import datetime

    local = datetime.datetime.now(tz=datetime.UTC).astimezone()
    return local.date().isoformat()


if __name__ == "__main__":
    sys.exit(main())
