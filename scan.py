#!/usr/bin/env python3
"""
`vs scan` — local security gate for any repository.

Walk into a repo, run one command, get a professional PASS/FAIL verdict on
whether it is safe to ship. This is a local, generalised twin of a CI
security gate: "do not assume the AI followed the rules — this is what actually
stops unsafe code from reaching prod."

It orchestrates three best-in-class open-source scanners (no wheel reinvented):

  - gitleaks  — committed secrets (tokens, keys, passwords). A hard stop.
  - trivy     — dependency CVEs (SCA) + IaC misconfig + secrets + licenses.
  - semgrep   — deep SAST: dangerous code constructs / OWASP antipatterns.

Each tool is resolved in this order: local binary -> `uvx` (semgrep) -> docker
image. Missing tools degrade to "skipped" instead of failing the gate, so the
command is useful on a fresh machine and gets deeper as you install more.

Exit code: 0 = PASS, 1 = FAIL (findings at/above the gate), 2 = error
(no scanner could run). Designed to drop straight into CI.

Usage (via the `vs` wrapper):
    vs scan                      # scan the current repo, gate = fail-on high
    vs scan ~/path/to/repo
    vs scan --fail-on critical   # only critical vulns/misconfig fail the gate
    vs scan --strict             # medium and semgrep WARNINGs also fail
    vs scan --explain            # print every finding, not just the worst
    vs scan --json               # machine-readable report for CI
    vs scan --install            # brew-install the missing native scanners
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

# Pinned-ish images used only when the native binary is absent. Override with
# the matching env var if you want to lock a digest.
GITLEAKS_IMAGE = os.environ.get("VS_GITLEAKS_IMAGE", "ghcr.io/gitleaks/gitleaks:latest")
TRIVY_IMAGE = os.environ.get("VS_TRIVY_IMAGE", "aquasec/trivy:latest")
SEMGREP_IMAGE = os.environ.get("VS_SEMGREP_IMAGE", "semgrep/semgrep:latest")

# Semgrep rulesets. These are free registry packs (fetched over the network on
# first run). p/secrets overlaps gitleaks intentionally — defence in depth.
SEMGREP_CONFIGS = ["p/security-audit", "p/secrets", "p/owasp-top-ten"]

SEV_ORDER = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "UNKNOWN": 0, "INFO": 0}
SEMGREP_SEV = {"ERROR": "HIGH", "WARNING": "MEDIUM", "INFO": "LOW"}

# ---------------------------------------------------------------------------
# terminal helpers
# ---------------------------------------------------------------------------
_TTY = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def bold(s): return _c("1", s)
def dim(s): return _c("2", s)
def red(s): return _c("31", s)
def green(s): return _c("32", s)
def yellow(s): return _c("33", s)
def cyan(s): return _c("36", s)


def have(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def docker_ok() -> bool:
    if not have("docker"):
        return False
    try:
        p = subprocess.run(["docker", "info"], capture_output=True, timeout=10)
        return p.returncode == 0
    except Exception:
        return False


def run(cmd: list[str], timeout: int) -> tuple[subprocess.CompletedProcess | None, float, str | None]:
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p, time.time() - t0, None
    except subprocess.TimeoutExpired:
        return None, time.time() - t0, "timeout"
    except FileNotFoundError:
        return None, time.time() - t0, "not found"
    except Exception as e:  # noqa: BLE001
        return None, time.time() - t0, str(e)[:80]


# ---------------------------------------------------------------------------
# scanners — each returns a dict {tool, mode, elapsed, findings, error} or
# {tool, unavailable, hint} when it cannot run at all.
# ---------------------------------------------------------------------------

def scan_gitleaks(path: str, timeout: int) -> dict[str, Any]:
    abspath = os.path.abspath(path)
    tmp = tempfile.mkdtemp(prefix="vsscan-gl-")
    report = os.path.join(tmp, "gitleaks.json")

    if have("gitleaks"):
        mode = "binary"
        cmd = ["gitleaks", "dir", abspath, "--report-format", "json",
               "--report-path", report, "--no-banner", "--exit-code", "0"]
    elif docker_ok():
        mode = "docker"
        cmd = ["docker", "run", "--rm", "-v", f"{abspath}:/repo:ro", "-v", f"{tmp}:/out",
               GITLEAKS_IMAGE, "dir", "/repo", "--report-format", "json",
               "--report-path", "/out/gitleaks.json", "--no-banner", "--exit-code", "0"]
    else:
        return {"tool": "gitleaks", "unavailable": True, "hint": "brew install gitleaks"}

    _, elapsed, err = run(cmd, timeout)
    findings: list[dict] = []
    try:
        with open(report) as f:
            data = json.load(f)
        for it in data or []:
            findings.append({
                "category": "secret", "severity": "CRITICAL",
                "id": it.get("RuleID"), "desc": it.get("Description"),
                "file": it.get("File"), "line": it.get("StartLine"),
            })
    except Exception:
        pass
    return {"tool": "gitleaks", "mode": mode, "elapsed": elapsed,
            "error": err if (err and not findings) else None, "findings": findings}


def scan_trivy(path: str, timeout: int) -> dict[str, Any]:
    abspath = os.path.abspath(path)
    scanners = "vuln,secret,misconfig"
    common = ["fs", "--quiet", "--format", "json", "--scanners", scanners,
              "--severity", "CRITICAL,HIGH,MEDIUM,LOW"]
    if have("trivy"):
        mode = "binary"
        cmd = ["trivy", *common, abspath]
    elif docker_ok():
        mode = "docker"
        cmd = ["docker", "run", "--rm", "-v", f"{abspath}:/repo:ro",
               TRIVY_IMAGE, *common, "/repo"]
    else:
        return {"tool": "trivy", "unavailable": True, "hint": "brew install trivy"}

    proc, elapsed, err = run(cmd, timeout)
    findings: list[dict] = []
    if proc and proc.stdout:
        try:
            data = json.loads(proc.stdout)
            for res in data.get("Results") or []:
                tgt = res.get("Target")
                for v in res.get("Vulnerabilities") or []:
                    findings.append({
                        "category": "vuln", "severity": (v.get("Severity") or "UNKNOWN").upper(),
                        "id": v.get("VulnerabilityID"), "pkg": v.get("PkgName"),
                        "installed": v.get("InstalledVersion"), "fixed": v.get("FixedVersion"),
                        "file": tgt,
                    })
                for m in res.get("Misconfigurations") or []:
                    findings.append({
                        "category": "misconfig", "severity": (m.get("Severity") or "UNKNOWN").upper(),
                        "id": m.get("ID"), "desc": m.get("Title"), "file": tgt,
                        "line": (m.get("CauseMetadata") or {}).get("StartLine"),
                    })
                for s in res.get("Secrets") or []:
                    findings.append({
                        "category": "secret", "severity": (s.get("Severity") or "HIGH").upper(),
                        "id": s.get("RuleID"), "desc": s.get("Title"), "file": tgt,
                        "line": s.get("StartLine"),
                    })
        except Exception as e:  # noqa: BLE001
            err = err or f"parse: {str(e)[:60]}"
    return {"tool": "trivy", "mode": mode, "elapsed": elapsed,
            "error": err if not findings else None, "findings": findings}


def scan_semgrep(path: str, timeout: int) -> dict[str, Any]:
    abspath = os.path.abspath(path)
    configs: list[str] = []
    for c in SEMGREP_CONFIGS:
        configs += ["--config", c]

    if have("semgrep"):
        mode = "binary"
        base, target = ["semgrep"], abspath
    elif have("uvx"):
        mode = "uvx"
        base, target = ["uvx", "semgrep"], abspath
    elif docker_ok():
        mode = "docker"
        base = ["docker", "run", "--rm", "-v", f"{abspath}:/src:ro", "-w", "/src", SEMGREP_IMAGE, "semgrep"]
        target = "/src"
    else:
        return {"tool": "semgrep", "unavailable": True, "hint": "uv tool install semgrep (or: brew install semgrep)"}

    cmd = base + ["scan", *configs, "--json", "--quiet", "--metrics=off",
                  "--timeout", "60", target]
    proc, elapsed, err = run(cmd, timeout)
    findings: list[dict] = []
    if proc and proc.stdout:
        try:
            data = json.loads(proc.stdout)
            for r in data.get("results") or []:
                extra = r.get("extra") or {}
                sev = SEMGREP_SEV.get((extra.get("severity") or "INFO").upper(), "LOW")
                findings.append({
                    "category": "sast", "severity": sev,
                    "id": r.get("check_id"), "desc": (extra.get("message") or "")[:160],
                    "file": r.get("path"), "line": (r.get("start") or {}).get("line"),
                })
        except Exception as e:  # noqa: BLE001
            err = err or f"parse: {str(e)[:60]}"
    return {"tool": "semgrep", "mode": mode, "elapsed": elapsed,
            "error": err if not findings else None, "findings": findings}


# ---------------------------------------------------------------------------
# gate + reporting
# ---------------------------------------------------------------------------

def gate_severities(fail_on: str, strict: bool) -> set[str]:
    if strict or fail_on == "medium":
        return {"CRITICAL", "HIGH", "MEDIUM"}
    if fail_on == "critical":
        return {"CRITICAL"}
    return {"CRITICAL", "HIGH"}  # default: high


def is_failing(f: dict, gate: set[str]) -> bool:
    # A committed secret always fails, regardless of the severity gate.
    if f["category"] == "secret":
        return True
    return f.get("severity", "UNKNOWN") in gate


def sev_counts(findings: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for f in findings:
        s = f.get("severity", "UNKNOWN")
        out[s] = out.get(s, 0) + 1
    return out


def fmt_counts(counts: dict[str, int]) -> str:
    parts = []
    for sev in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
        if counts.get(sev):
            label = f"{counts[sev]} {sev[:4]}"
            color = red if sev in ("CRITICAL", "HIGH") else yellow
            parts.append(color(label))
    return " ".join(parts) if parts else green("clean")


def finding_line(f: dict) -> str:
    sev = f.get("severity", "?")
    color = red if sev in ("CRITICAL", "HIGH") else (yellow if sev == "MEDIUM" else dim)
    loc = f.get("file") or ""
    if f.get("line"):
        loc = f"{loc}:{f['line']}"
    ident = f.get("id") or ""
    tail = ""
    if f["category"] == "vuln":
        tail = f"{f.get('pkg')}@{f.get('installed')}"
        if f.get("fixed"):
            tail += dim(f" → fix {f['fixed']}")
    else:
        tail = (f.get("desc") or "")[:80]
    return f"  {color(f'{sev:<8}')} {cyan(f['category']):<9} {ident}  {dim(loc)}  {tail}"


def print_report(path: str, results: list[dict], gate: set[str], fail_on: str,
                 strict: bool, explain: bool) -> int:
    print()
    print(bold("━━━ vs scan ━━━") + dim("  security gate"))
    print(f"repo: {bold(os.path.abspath(path))}")
    print(dim(f"gate: fail-on={fail_on}  strict={'on' if strict else 'off'}  "
              f"(secrets always fail)"))
    print()

    all_findings: list[dict] = []
    ran_any = False
    print(bold(f"  {'scanner':<10} {'result':<28} detail"))
    for r in results:
        tool = r["tool"]
        if r.get("unavailable"):
            print(f"  {tool:<10} {dim('— not installed'):<28}   {dim(r.get('hint',''))}")
            continue
        ran_any = True
        f = r.get("findings", [])
        all_findings += f
        if r.get("error"):
            result = yellow(f"! {r['error']}")
        else:
            result = fmt_counts(sev_counts(f))
        detail = dim(f"{r.get('mode','')}, {r.get('elapsed',0):.1f}s")
        # pad without counting ANSI codes
        pad = 28 + (len(result) - len(_strip(result)))
        print(f"  {tool:<10} {result:<{pad}}   {detail}")

    if not ran_any:
        print()
        print(red(bold("VERDICT: ERROR")) + " — no scanner could run.")
        print(dim("  install at least one: brew install trivy gitleaks  |  uv tool install semgrep"))
        return 2

    failing = [f for f in all_findings if is_failing(f, gate)]
    failing.sort(key=lambda f: SEV_ORDER.get(f.get("severity", "UNKNOWN"), 0), reverse=True)

    shown = failing if failing else all_findings
    shown = sorted(shown, key=lambda f: SEV_ORDER.get(f.get("severity", "UNKNOWN"), 0), reverse=True)
    if shown:
        print()
        header = "gate-failing findings" if failing else "findings (all below gate)"
        print(bold(f"{header} (worst first):"))
        limit = len(shown) if explain else 12
        for f in shown[:limit]:
            print(finding_line(f))
        if not explain and len(shown) > limit:
            print(dim(f"  … {len(shown) - limit} more — run `vs scan --explain`"))

    print()
    n_secret = sum(1 for f in failing if f["category"] == "secret")
    n_crit = sum(1 for f in failing if f.get("severity") == "CRITICAL")
    n_high = sum(1 for f in failing if f.get("severity") == "HIGH")
    n_med = sum(1 for f in failing if f.get("severity") == "MEDIUM")

    if failing:
        reason = []
        if n_secret:
            reason.append(f"{n_secret} secret" + ("s" if n_secret != 1 else ""))
        if n_crit:
            reason.append(f"{n_crit} critical")
        if n_high:
            reason.append(f"{n_high} high")
        if n_med:
            reason.append(f"{n_med} medium")
        print(red(bold("VERDICT: ✗ FAIL")) + " — do not merge this repo.")
        print("  " + dim("above gate: ") + ", ".join(reason))
        print("  " + dim("fix these, then re-run `vs scan`. Full list: `vs scan --explain`."))
        return 1

    print(green(bold("VERDICT: ✓ PASS")) + " — no findings at or above the gate.")
    if all_findings:
        print("  " + dim(f"{len(all_findings)} lower-severity finding(s) noted; see `vs scan --strict`."))
    return 0


def _strip(s: str) -> str:
    import re
    return re.sub(r"\033\[[0-9;]*m", "", s)


def do_install() -> None:
    if not have("brew"):
        print("Homebrew not found — install scanners manually.", file=sys.stderr)
        return
    for tool in ("trivy", "gitleaks"):
        if not have(tool):
            print(cyan(f"→ brew install {tool}"))
            subprocess.run(["brew", "install", tool], check=False)
    if not have("semgrep") and not have("uvx"):
        print(cyan("→ uv tool install semgrep"))
        subprocess.run(["uv", "tool", "install", "semgrep"], check=False)


def main() -> int:
    ap = argparse.ArgumentParser(prog="vs scan", description="local security gate for a repo")
    ap.add_argument("path", nargs="?", default=".", help="repo path to scan (default: .)")
    ap.add_argument("--fail-on", choices=["critical", "high", "medium"], default="high",
                    help="minimum severity that fails the gate (default: high)")
    ap.add_argument("--strict", action="store_true", help="also fail on medium / semgrep WARNING")
    ap.add_argument("--explain", action="store_true", help="print every finding, not just the top")
    ap.add_argument("--json", action="store_true", help="machine-readable JSON report to stdout")
    ap.add_argument("--timeout", type=int, default=600, help="per-scanner timeout in seconds")
    ap.add_argument("--no-gitleaks", action="store_true")
    ap.add_argument("--no-trivy", action="store_true")
    ap.add_argument("--no-semgrep", action="store_true")
    ap.add_argument("--install", action="store_true", help="brew/uv-install missing native scanners and exit")
    args = ap.parse_args()

    if args.install:
        do_install()
        return 0

    path = os.path.expanduser(args.path)
    if not os.path.isdir(path):
        print(f"not a directory: {path}", file=sys.stderr)
        return 2

    results: list[dict] = []
    if not args.no_gitleaks:
        results.append(scan_gitleaks(path, args.timeout))
    if not args.no_trivy:
        results.append(scan_trivy(path, args.timeout))
    if not args.no_semgrep:
        results.append(scan_semgrep(path, args.timeout))

    gate = gate_severities(args.fail_on, args.strict)

    if args.json:
        all_findings = [f for r in results for f in r.get("findings", [])]
        failing = [f for f in all_findings if is_failing(f, gate)]
        report = {
            "repo": os.path.abspath(path),
            "gate": {"fail_on": args.fail_on, "strict": args.strict},
            "scanners": [
                {k: v for k, v in r.items() if k != "findings"} | {"findings": len(r.get("findings", []))}
                for r in results
            ],
            "findings": all_findings,
            "verdict": "fail" if failing else ("error" if not any(not r.get("unavailable") for r in results) else "pass"),
            "failing_count": len(failing),
        }
        print(json.dumps(report, indent=2))
        return 1 if failing else (2 if report["verdict"] == "error" else 0)

    return print_report(path, results, gate, args.fail_on, args.strict, args.explain)


if __name__ == "__main__":
    sys.exit(main())
