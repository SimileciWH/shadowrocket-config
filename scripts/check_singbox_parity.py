#!/usr/bin/env python3
"""Read-only parity checker: sr_ai_secure_final.conf (SSOT) vs sing-box config.json.

Prints missing DIRECT / CORP-WINDOWS / PROXY rules, dns.rules count, and VPS direct IP
coverage without printing any proxy credentials, UUIDs, passwords, or keys.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Set, Tuple

VPS_DIRECT_IPS = {
    "95.169.1.190/32": "bwg-vps",
    "166.1.247.138/32": "dedione-lax",
}


def parse_sr_conf(path: Path) -> Dict[str, List[Tuple[str, str]]]:
    groups: Dict[str, List[Tuple[str, str]]] = {
        "DIRECT": [],
        "CORP-WINDOWS": [],
        "PROXY": [],
    }
    in_rule = False
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = raw.strip()
        if s == "[Rule]":
            in_rule = True
            continue
        if in_rule and s.startswith("[") and s.endswith("]"):
            break
        if not in_rule or not s or s.startswith("#") or s.startswith(";"):
            continue
        parts = [p.strip() for p in s.split(",")]
        if len(parts) < 3:
            continue
        rtype, value, target = parts[0], parts[1], parts[2]
        if target in groups and rtype in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "IP-CIDR"):
            groups[target].append((rtype, value))
    return groups


def _is_private_cidr(cidr: str) -> bool:
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        return net.is_private or net.is_loopback or net.is_link_local or net.is_multicast
    except ValueError:
        return False


def _collect_singbox_rules(cfg: dict, outbounds: Set[str], skip_private: bool = False) -> Dict[str, Set[str]]:
    found: Dict[str, Set[str]] = {
        "DOMAIN": set(),
        "DOMAIN-SUFFIX": set(),
        "DOMAIN-KEYWORD": set(),
        "IP-CIDR": set(),
    }
    for rule in cfg.get("route", {}).get("rules", []):
        if rule.get("outbound") not in outbounds:
            continue
        if rule.get("ip_is_private") and skip_private:
            found["IP-CIDR"].add("__PRIVATE__")
        for v in rule.get("domain", []) or []:
            found["DOMAIN"].add(str(v).lower())
        for v in rule.get("domain_suffix", []) or []:
            found["DOMAIN-SUFFIX"].add(str(v).lower().lstrip("."))
        for v in rule.get("domain_keyword", []) or []:
            found["DOMAIN-KEYWORD"].add(str(v).lower())
        for v in rule.get("ip_cidr", []) or []:
            found["IP-CIDR"].add(str(v))
    return found


def _domain_covered(rtype: str, value: str, found: Dict[str, Set[str]]) -> bool:
    v = value.lower().lstrip(".")
    if v in found[rtype]:
        return True
    if rtype == "DOMAIN":
        if v in found["DOMAIN-SUFFIX"]:
            return True
        if any(v.endswith("." + sfx) for sfx in found["DOMAIN-SUFFIX"]):
            return True
        if any(kw in v for kw in found["DOMAIN-KEYWORD"]):
            return True
    elif rtype == "DOMAIN-SUFFIX":
        if any(v.endswith("." + sfx) for sfx in found["DOMAIN-SUFFIX"]):
            return True
        if any(kw in v for kw in found["DOMAIN-KEYWORD"]):
            return True
    return False


def _cidr_covered(value: str, found_cidrs: Set[str]) -> bool:
    if value in found_cidrs:
        return True
    if "__PRIVATE__" in found_cidrs and _is_private_cidr(value):
        return True
    return False


def check_parity(
    sr_conf: Path,
    sb_cfg: dict,
    check_corp: bool = True,
) -> dict:
    sr_groups = parse_sr_conf(sr_conf)
    mapping: List[Tuple[str, Set[str], bool]] = [
        ("DIRECT", {"direct"}, True),
        ("PROXY", {"proxy"}, False),
    ]
    if check_corp:
        mapping.append(("CORP-WINDOWS", {"corp-windows", "corp-socks"}, False))

    missing: Dict[str, List[str]] = {}
    for target, sb_outs, skip_priv in mapping:
        found = _collect_singbox_rules(sb_cfg, sb_outs, skip_private=skip_priv)
        miss_items: List[str] = []
        for rtype, val in sr_groups[target]:
            if rtype == "IP-CIDR":
                if not _cidr_covered(val, found["IP-CIDR"]):
                    miss_items.append(f"{rtype},{val}")
            else:
                if not _domain_covered(rtype, val, found):
                    miss_items.append(f"{rtype},{val}")
        missing[target] = sorted(set(miss_items))

    direct_cidrs = _collect_singbox_rules(sb_cfg, {"direct"}, skip_private=False)["IP-CIDR"]
    missing_vps_ips = [f"{cidr} ({label})" for cidr, label in VPS_DIRECT_IPS.items() if cidr not in direct_cidrs]

    dns_rules = sb_cfg.get("dns", {}).get("rules", []) or []
    login_ts_dns_idx = None
    ts_dns_idx = None
    for idx, r in enumerate(dns_rules):
        doms = [str(x).lower() for x in (r.get("domain", []) or [])]
        sfxs = [str(x).lower().lstrip(".") for x in (r.get("domain_suffix", []) or [])]
        if login_ts_dns_idx is None and "login.tailscale.com" in doms and r.get("server") == "doh-proxy":
            login_ts_dns_idx = idx
        if ts_dns_idx is None and "tailscale.com" in sfxs and r.get("server") in ("local-dns", "cn-doh"):
            ts_dns_idx = idx

    dns_order_ok = (
        len(dns_rules) > 0
        and login_ts_dns_idx is not None
        and ts_dns_idx is not None
        and login_ts_dns_idx < ts_dns_idx
    )

    return {
        "missing": missing,
        "missing_vps_ips": missing_vps_ips,
        "dns_rules_count": len(dns_rules),
        "dns_order_ok": dns_order_ok,
        "login_ts_dns_idx": login_ts_dns_idx,
        "ts_dns_idx": ts_dns_idx,
    }


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check sing-box parity against sr_ai_secure_final.conf")
    parser.add_argument(
        "--sr-conf",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "sr_ai_secure_final.conf",
    )
    parser.add_argument("--sing-box", required=True, help="Path to sing-box config.json, or '-' for stdin")
    parser.add_argument("--no-corp", action="store_true", help="Skip CORP-WINDOWS checks (e.g. Mac mini)")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.sing_box == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.sing_box).read_text(encoding="utf-8")
    sb_cfg = json.loads(raw)

    res = check_parity(args.sr_conf, sb_cfg, check_corp=not args.no_corp)
    total_missing = sum(len(v) for v in res["missing"].values())
    ok = total_missing == 0 and len(res["missing_vps_ips"]) == 0 and res["dns_order_ok"]

    if args.json:
        print(json.dumps({"ok": ok, **res}, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if ok else "DRIFT"
        print(f"[SINGBOX-PARITY:{status}] dns_rules={res['dns_rules_count']} dns_order_ok={res['dns_order_ok']}")
        for group, items in res["missing"].items():
            print(f"  missing {group}: {len(items)}" + (f" -> {items}" if items else ""))
        print(
            f"  missing vps direct ips: {len(res['missing_vps_ips'])}"
            + (f" -> {res['missing_vps_ips']}" if res["missing_vps_ips"] else "")
        )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
