#!/usr/bin/env python3
"""Zero-secret SSOT sing-box profile compiler from sr_ai_secure_final.conf.

Reads PROXY, DIRECT, HOME-MACMINI, and CORP-WINDOWS rules from sr_ai_secure_final.conf,
preserves existing host `inbounds`, `outbounds`, and `experimental` blocks untouched
(never printing or modifying credentials), and outputs a zero-DNS-leak `config.json`
compatible with both sing-box 1.13.12 and sing-box 1.14.x for `home` and `corp` profiles.
"""

from __future__ import annotations

import argparse
import copy
import ipaddress
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

REJECT_DEAD_DOMAINS: Tuple[str, ...] = (
    "discovery-announce-v6.syncthing.net",
    "metadata.google.internal",
    "brunhild.challenges.cloudflare.com",
    "a.v.smtcdns.com",
    "staging.to-do.microsoft.com",
    "staging.to-do.officeppe.com",
)

CORP_PUBLIC_DIRECT_DOMAINS: Tuple[str, ...] = (
    "ezgo.realsil.com.cn",
    "mail.realtek.com",
)

CORP_DEFAULT_SUFFIXES: Tuple[str, ...] = (
    "realtek.com",
    "realtek.com.tw",
    "realsil.com.cn",
    "rtkbf.com",
    "raymx-micro.com",
    "twca.com.tw",
)

CORE_DIRECT_CIDRS: Tuple[str, ...] = (
    "100.64.0.0/10",
    "111.231.15.226/32",
    "119.45.119.171/32",
    "95.169.1.190/32",
    "166.1.247.138/32",
    "43.172.71.245/32",
    "223.5.5.5/32",
    "119.29.29.29/32",
)

RULESET_TAGS: Tuple[str, ...] = (
    "geosite-cn",
    "geosite-geolocation-!cn",
    "geoip-cn",
)


def _dedupe_preserve(items: Iterable[str], lower: bool = True) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for raw in items:
        val = str(raw or "").strip()
        if not val:
            continue
        norm = val.lower().lstrip(".") if lower else val
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            out.append(norm if lower else val)
    return out


def _is_private_or_loopback_cidr(cidr: str) -> bool:
    try:
        net = ipaddress.ip_network(cidr, strict=False)
        return (
            net.version == 4
            and (net.is_private or net.is_loopback or net.is_link_local)
            and not cidr.startswith("100.64.")
        )
    except ValueError:
        return False


def parse_ssot_rules(sr_conf_path: Path) -> Dict[str, Dict[str, List[str]]]:
    """Parse [Rule] from sr_ai_secure_final.conf into target buckets."""
    buckets: Dict[str, Dict[str, List[str]]] = {
        target: {"DOMAIN": [], "DOMAIN-SUFFIX": [], "DOMAIN-KEYWORD": [], "IP-CIDR": []}
        for target in ("PROXY", "DIRECT", "CORP-WINDOWS")
    }
    in_rules = False
    for raw_line in sr_conf_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line == "[Rule]":
            in_rules = True
            continue
        if in_rules and line.startswith("[") and line.endswith("]"):
            break
        if not in_rules:
            continue

        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        rtype = parts[0].upper()
        value = parts[1].strip()
        target = parts[2].strip()
        if rtype not in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "IP-CIDR"):
            continue
        if target == "HOME-MACMINI":
            target = "DIRECT"
        if target in buckets:
            buckets[target][rtype].append(value)

    for target in buckets:
        for rtype in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD"):
            buckets[target][rtype] = _dedupe_preserve(buckets[target][rtype], lower=True)
        buckets[target]["IP-CIDR"] = _dedupe_preserve(buckets[target]["IP-CIDR"], lower=False)
    return buckets


def _emit_domain_matcher_rules(
    domains: Sequence[str],
    suffixes: Sequence[str],
    keywords: Sequence[str],
    extra: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Emit separate sing-box rule dicts per matcher type so different RuleItems never AND together."""
    rules: List[Dict[str, Any]] = []
    if domains:
        rules.append({"domain": list(domains), **extra})
    if suffixes:
        rules.append({"domain_suffix": list(suffixes), **extra})
    if keywords:
        rules.append({"domain_keyword": list(keywords), **extra})
    return rules


def _join_ruleset_path(rulesets_dir: str, filename: str) -> str:
    sep = "\\" if ("\\" in rulesets_dir and "/" not in rulesets_dir) else "/"
    base = rulesets_dir.rstrip("/\\")
    return f"{base}{sep}{filename}"


def _resolve_rule_sets(
    base_cfg: Dict[str, Any],
    rulesets_dir: Optional[str],
) -> Tuple[List[Dict[str, Any]], Set[str]]:
    if rulesets_dir:
        rule_sets = [
            {
                "tag": tag,
                "type": "local",
                "format": "binary",
                "path": _join_ruleset_path(rulesets_dir, f"{tag}.srs"),
            }
            for tag in RULESET_TAGS
        ]
        return rule_sets, set(RULESET_TAGS)

    existing = copy.deepcopy((base_cfg.get("route") or {}).get("rule_set") or [])
    available = {str(item.get("tag") or "") for item in existing if isinstance(item, dict) and item.get("tag")}
    return existing, available


def _detect_corp_outbound_tag(base_cfg: Dict[str, Any]) -> Optional[str]:
    tags = [str(o.get("tag") or "") for o in (base_cfg.get("outbounds") or []) if isinstance(o, dict)]
    for candidate in ("corp-socks", "corp-windows"):
        if candidate in tags:
            return candidate
    return None


def _extract_outbound_ipv4_cidrs(base_cfg: Dict[str, Any]) -> List[str]:
    cidrs: List[str] = []
    for ob in base_cfg.get("outbounds") or []:
        if not isinstance(ob, dict):
            continue
        srv = str(ob.get("server") or "").strip()
        if not srv:
            continue
        try:
            ip = ipaddress.ip_address(srv)
            if ip.version == 4 and not ip.is_loopback and not ip.is_private:
                cidrs.append(f"{ip}/32")
        except ValueError:
            continue
    return cidrs


def _extract_probe_inbound_rules(base_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    preserved: List[Dict[str, Any]] = []
    for rule in (base_cfg.get("route") or {}).get("rules") or []:
        if not isinstance(rule, dict):
            continue
        inb = rule.get("inbound")
        if isinstance(inb, str):
            inb_list = [inb]
        elif isinstance(inb, list):
            inb_list = [str(x) for x in inb if x]
        else:
            continue
        if inb_list and all(tag.startswith("probe-") for tag in inb_list):
            r_copy = copy.deepcopy(rule)
            r_copy["inbound"] = inb_list
            if "outbound" in r_copy and "action" not in r_copy:
                r_copy = {"inbound": inb_list, "action": "route", "outbound": r_copy["outbound"]}
            preserved.append(r_copy)
    return preserved


def build_dns_config(
    profile: str,
    ssot: Dict[str, Dict[str, List[str]]],
    available_rulesets: Set[str],
    sb_version: str = "auto",
) -> Dict[str, Any]:
    """Build zero-DNS-leak sing-box DNS block for `home` or `corp` profile."""
    _ = sb_version  # Both sing-box 1.13.12 and 1.14.x natively require new type/server DNS definitions.
    doh_proxy_srv = {
        "type": "https",
        "tag": "doh-proxy",
        "server": "1.1.1.1",
        "server_port": 443,
        "path": "/dns-query",
        "tls": {"server_name": "cloudflare-dns.com"},
        "detour": "proxy",
    }

    corp_suffixes = _dedupe_preserve([*CORP_DEFAULT_SUFFIXES, *ssot["CORP-WINDOWS"]["DOMAIN-SUFFIX"]])
    corp_domains = _dedupe_preserve([*CORP_PUBLIC_DIRECT_DOMAINS, *ssot["CORP-WINDOWS"]["DOMAIN"]])

    proxy_domains = ssot["PROXY"]["DOMAIN"]
    proxy_suffixes = ssot["PROXY"]["DOMAIN-SUFFIX"]
    proxy_keywords = ssot["PROXY"]["DOMAIN-KEYWORD"]

    direct_domains = ssot["DIRECT"]["DOMAIN"]
    direct_suffixes = ssot["DIRECT"]["DOMAIN-SUFFIX"]
    direct_keywords = ssot["DIRECT"]["DOMAIN-KEYWORD"]

    dns_rules: List[Dict[str, Any]] = []

    if profile == "home":
        servers = [
            {"type": "local", "tag": "local-dns"},
            doh_proxy_srv,
        ]
        domestic_server = "local-dns"
    elif profile == "corp":
        servers = [
            {"type": "local", "tag": "corp-dns"},
            {
                "type": "https",
                "tag": "cn-doh",
                "server": "223.5.5.5",
                "server_port": 443,
                "path": "/dns-query",
                "detour": "direct",
            },
            doh_proxy_srv,
        ]
        domestic_server = "cn-doh"
        dns_rules.extend(
            _emit_domain_matcher_rules(
                corp_domains,
                corp_suffixes,
                ssot["CORP-WINDOWS"]["DOMAIN-KEYWORD"],
                {"server": "corp-dns"},
            )
        )
        corp_sfx_set = set(corp_suffixes)
        corp_dom_set = set(corp_domains)
        direct_domains = [d for d in direct_domains if d not in corp_dom_set]
        direct_suffixes = [s for s in direct_suffixes if s not in corp_sfx_set]
    else:
        raise ValueError(f"Unsupported profile: {profile}")

    # Explicit overseas / AI / Tailscale login domains BEFORE domestic .cn / tailscale.com rules
    dns_rules.extend(
        _emit_domain_matcher_rules(
            proxy_domains,
            proxy_suffixes,
            proxy_keywords,
            {"server": "doh-proxy"},
        )
    )

    # Explicit domestic rules
    dns_rules.extend(
        _emit_domain_matcher_rules(
            direct_domains,
            direct_suffixes,
            direct_keywords,
            {"server": domestic_server},
        )
    )

    if "geosite-cn" in available_rulesets:
        dns_rules.append({"rule_set": ["geosite-cn"], "server": domestic_server})
    if "geosite-geolocation-!cn" in available_rulesets:
        dns_rules.append({"rule_set": ["geosite-geolocation-!cn"], "server": "doh-proxy"})

    return {
        "servers": servers,
        "rules": dns_rules,
        "final": "doh-proxy",
        "strategy": "ipv4_only",
        "independent_cache": True,
    }


def compile_singbox_config(
    base_cfg: Dict[str, Any],
    sr_conf_path: Path,
    profile: str,
    rulesets_dir: Optional[str] = None,
    sb_version: str = "auto",
) -> Dict[str, Any]:
    """Compile a host sing-box config preserving credentials and enforcing zero-DNS-leak SSOT routing."""
    if profile not in ("home", "corp"):
        raise ValueError(f"profile must be 'home' or 'corp', got {profile!r}")

    ssot = parse_ssot_rules(sr_conf_path)
    rule_sets, available_rulesets = _resolve_rule_sets(base_cfg, rulesets_dir)
    dns_cfg = build_dns_config(profile, ssot, available_rulesets, sb_version=sb_version)

    corp_public_domains = _dedupe_preserve(CORP_PUBLIC_DIRECT_DOMAINS)
    corp_tunnel_domains = _dedupe_preserve(
        [d for d in ssot["CORP-WINDOWS"]["DOMAIN"] if d not in set(corp_public_domains)]
    )
    corp_suffixes = _dedupe_preserve([*CORP_DEFAULT_SUFFIXES, *ssot["CORP-WINDOWS"]["DOMAIN-SUFFIX"]])
    corp_keywords = ssot["CORP-WINDOWS"]["DOMAIN-KEYWORD"]
    corp_cidrs = ssot["CORP-WINDOWS"]["IP-CIDR"]

    route_rules: List[Dict[str, Any]] = []

    # 1) Sniff protocol/SNI
    route_rules.append({"action": "sniff"})

    # 2) Preserve isolated probe-... inbound rules from base config
    route_rules.extend(_extract_probe_inbound_rules(base_cfg))

    # 3) Reject dead domains, cloud metadata, and IPv6-only noise hosts immediately
    route_rules.append({"domain": list(REJECT_DEAD_DOMAINS), "action": "reject"})

    # 4) Corporate domains and intranet CIDRs (before ip_is_private -> direct)
    if profile == "home":
        route_rules.append({"domain": corp_public_domains, "action": "route", "outbound": "direct"})
        corp_tag = _detect_corp_outbound_tag(base_cfg)
        if corp_tag:
            route_rules.extend(
                _emit_domain_matcher_rules(
                    corp_tunnel_domains,
                    corp_suffixes,
                    corp_keywords,
                    {"action": "route", "outbound": corp_tag},
                )
            )
            if corp_cidrs:
                route_rules.append({"ip_cidr": list(corp_cidrs), "action": "route", "outbound": corp_tag})
    else:
        all_corp_domains = _dedupe_preserve([*corp_public_domains, *corp_tunnel_domains])
        route_rules.extend(
            _emit_domain_matcher_rules(
                all_corp_domains,
                corp_suffixes,
                corp_keywords,
                {"action": "resolve", "server": "corp-dns", "strategy": "ipv4_only"},
            )
        )
        route_rules.extend(
            _emit_domain_matcher_rules(
                all_corp_domains,
                corp_suffixes,
                corp_keywords,
                {"action": "route", "outbound": "direct"},
            )
        )
        if corp_cidrs:
            route_rules.append({"ip_cidr": list(corp_cidrs), "action": "route", "outbound": "direct"})

    # 5) Private LAN IPs + Tailscale CGNAT + 5 VPS public IPs + Domestic DNS + SSOT non-private DIRECT CIDRs
    route_rules.append({"ip_is_private": True, "action": "route", "outbound": "direct"})
    ssot_direct_nonpriv_cidrs = [
        c for c in ssot["DIRECT"]["IP-CIDR"] if not _is_private_or_loopback_cidr(c)
    ]
    direct_cidrs = _dedupe_preserve(
        [*CORE_DIRECT_CIDRS, *_extract_outbound_ipv4_cidrs(base_cfg), *ssot_direct_nonpriv_cidrs],
        lower=False,
    )
    route_rules.append({"ip_cidr": direct_cidrs, "action": "route", "outbound": "direct"})

    # 6) Explicit overseas / AI / Tailscale control plane: reject UDP (1ms QUIC fallback to TCP), then proxy
    route_rules.extend(
        _emit_domain_matcher_rules(
            ssot["PROXY"]["DOMAIN"],
            ssot["PROXY"]["DOMAIN-SUFFIX"],
            ssot["PROXY"]["DOMAIN-KEYWORD"],
            {"network": "udp", "action": "reject"},
        )
    )
    route_rules.extend(
        _emit_domain_matcher_rules(
            ssot["PROXY"]["DOMAIN"],
            ssot["PROXY"]["DOMAIN-SUFFIX"],
            ssot["PROXY"]["DOMAIN-KEYWORD"],
            {"action": "route", "outbound": "proxy"},
        )
    )
    if ssot["PROXY"]["IP-CIDR"]:
        route_rules.append({"ip_cidr": list(ssot["PROXY"]["IP-CIDR"]), "network": "udp", "action": "reject"})
        route_rules.append({"ip_cidr": list(ssot["PROXY"]["IP-CIDR"]), "action": "route", "outbound": "proxy"})

    # 7) Explicit domestic domains (including .cn) + geosite-cn -> direct
    direct_doms = ssot["DIRECT"]["DOMAIN"]
    direct_sfxs = ssot["DIRECT"]["DOMAIN-SUFFIX"]
    if profile == "corp":
        corp_dom_set = set([*corp_public_domains, *corp_tunnel_domains])
        corp_sfx_set = set(corp_suffixes)
        direct_doms = [d for d in direct_doms if d not in corp_dom_set]
        direct_sfxs = [s for s in direct_sfxs if s not in corp_sfx_set]
    else:
        pub_corp_set = set(corp_public_domains)
        direct_doms = [d for d in direct_doms if d not in pub_corp_set]

    route_rules.extend(
        _emit_domain_matcher_rules(
            direct_doms,
            direct_sfxs,
            ssot["DIRECT"]["DOMAIN-KEYWORD"],
            {"action": "route", "outbound": "direct"},
        )
    )
    if "geosite-cn" in available_rulesets:
        route_rules.append({"rule_set": ["geosite-cn"], "action": "route", "outbound": "direct"})

    # 8) geosite-geolocation-!cn: reject UDP, then proxy
    if "geosite-geolocation-!cn" in available_rulesets:
        route_rules.append({"rule_set": ["geosite-geolocation-!cn"], "network": "udp", "action": "reject"})
        route_rules.append({"rule_set": ["geosite-geolocation-!cn"], "action": "route", "outbound": "proxy"})

    # 9) Unknown domain zero-leak resolution via doh-proxy -> geoip-cn direct
    route_rules.append({"action": "resolve", "server": "doh-proxy", "strategy": "ipv4_only"})
    if "geoip-cn" in available_rulesets:
        route_rules.append({"rule_set": ["geoip-cn"], "action": "route", "outbound": "direct"})

    # 10) Final guards before final=proxy: block proxy UDP and pure IPv6
    route_rules.append({"network": "udp", "action": "reject"})
    route_rules.append({"ip_cidr": ["::/0"], "action": "reject"})

    old_route = base_cfg.get("route") or {}
    new_route: Dict[str, Any] = {
        "default_domain_resolver": "local-dns" if profile == "home" else "cn-doh",
    }
    if "auto_detect_interface" in old_route and old_route["auto_detect_interface"] is not None:
        new_route["auto_detect_interface"] = old_route["auto_detect_interface"]
    if rule_sets:
        new_route["rule_set"] = rule_sets
    new_route["rules"] = route_rules
    new_route["final"] = "proxy"

    # Assemble top-level config preserving existing non-routing keys and exact credentials
    out_cfg: Dict[str, Any] = {}
    if "log" in base_cfg:
        out_cfg["log"] = copy.deepcopy(base_cfg["log"])
    else:
        out_cfg["log"] = {"level": "warn", "timestamp": True}
    out_cfg["dns"] = dns_cfg
    for key in base_cfg:
        if key in ("log", "dns", "route"):
            continue
        out_cfg[key] = copy.deepcopy(base_cfg[key])
    out_cfg["route"] = new_route
    return out_cfg


def _write_json_atomic_0600(target_path: Path, text: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if target_path.exists():
        try:
            mode = target_path.stat().st_mode & 0o777
        except OSError:
            mode = 0o600
    fd, tmp_str = tempfile.mkstemp(prefix=".sb-cfg-", suffix=".tmp", dir=str(target_path.parent))
    try:
        os.chmod(tmp_str, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_str, target_path)
    except Exception:
        try:
            os.unlink(tmp_str)
        except OSError:
            pass
        raise


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile zero-DNS-leak sing-box profile from sr_ai_secure_final.conf SSOT."
    )
    parser.add_argument(
        "--sr-conf",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "sr_ai_secure_final.conf",
        help="Path to sr_ai_secure_final.conf SSOT.",
    )
    parser.add_argument(
        "--base-config",
        "--input",
        "-i",
        "-c",
        dest="base_config",
        required=True,
        help="Existing host sing-box config.json path (or '-' for stdin).",
    )
    parser.add_argument(
        "--output",
        "-o",
        default="-",
        help="Output config.json path (default '-' for stdout).",
    )
    parser.add_argument(
        "--profile",
        choices=("home", "corp"),
        required=True,
        help="Target network environment profile ('home' or 'corp').",
    )
    parser.add_argument(
        "--rulesets-dir",
        default=None,
        help="Directory containing local .srs binary rule-sets (geosite-cn, geosite-geolocation-!cn, geoip-cn).",
    )
    parser.add_argument(
        "--sb-version",
        default="auto",
        help="Target sing-box version hint ('auto', '1.13', '1.14').",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.base_config == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(args.base_config).read_text(encoding="utf-8")
    base_cfg = json.loads(raw)

    compiled = compile_singbox_config(
        base_cfg=base_cfg,
        sr_conf_path=args.sr_conf,
        profile=args.profile,
        rulesets_dir=args.rulesets_dir,
        sb_version=args.sb_version,
    )
    rendered = json.dumps(compiled, ensure_ascii=False, indent=2) + "\n"

    if args.output == "-":
        sys.stdout.write(rendered)
    else:
        _write_json_atomic_0600(Path(args.output), rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
