#!/usr/bin/env python3
"""Verify Shadowrocket flat PROXY=fallback proxy group & zero secret leaks."""

from __future__ import annotations

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONF_PATH = ROOT / "sr_ai_secure_final.conf"


def _resolve_snapshot_path(text: str) -> tuple[str, pathlib.Path]:
    m = re.search(r"^# Shadowrocket Config Version:\s*((\d{4})\.(\d{2})\.(\d{2})(?:\.(\d+))?)\s*$", text, re.MULTILINE)
    if not m:
        raise AssertionError("Missing '# Shadowrocket Config Version: YYYY.MM.DD[.N]' header")
    version_str, yyyy, mm, dd, rev = m.groups()
    suffix = f"_{rev}" if rev else ""
    return version_str, ROOT / "versions" / f"sr_ai_secure_final_{yyyy}{mm}{dd}{suffix}.conf"


def _parse_proxy_group_lines(text: str) -> dict[str, str]:
    groups: dict[str, str] = {}
    in_pg = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_pg = line == "[Proxy Group]"
            continue
        if in_pg and "=" in line:
            k, v = line.split("=", 1)
            groups[k.strip()] = v.strip()
    return groups


class FallbackProxyGroupTests(unittest.TestCase):
    def test_proxy_group_defines_flat_proxy_fallback_and_regex(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        groups = _parse_proxy_group_lines(text)
        self.assertIn("PROXY", groups)
        self.assertNotIn("AUTO-CA-RESI", groups)

        proxy_val = groups["PROXY"]
        self.assertTrue(proxy_val.startswith("fallback,"))
        self.assertIn("url=http://www.gstatic.com/generate_204", proxy_val)
        self.assertIn("interval=180", proxy_val)
        self.assertIn("timeout=5", proxy_val)
        m = re.search(r"policy-regex-filter=(.+)$", proxy_val)
        self.assertIsNotNone(m)
        pat_raw = m.group(1)
        if pat_raw.startswith("(?i)"):
            pat = re.compile(pat_raw[4:], re.IGNORECASE)
        else:
            pat = re.compile(pat_raw)

        # Must match primary BWG and standby DediOne CA residential nodes
        for should_match in (
            "BWG-PXY4FREE-CALIFORNIA",
            "DediOne-LAX-CMIN2-CA-Resi",
            "bwg_california_resi",
            "dedione-lax-ca-resi",
        ):
            self.assertIsNotNone(pat.search(should_match), f"Expected regex to match {should_match}")

        # Must reject direct datacenter nodes, US-LA legacy node, RU node, and corp tunnel
        for should_reject in (
            "justg-vps-RU-direct",
            "CORP-WINDOWS",
            "HOME-MACMINI",
            "DediOne-LAX-CMIN2-Direct",
            "BWG-VPS-DIRECT",
            "BWG-US-LA",
        ):
            self.assertIsNone(pat.search(should_reject), f"Expected regex to reject {should_reject}")

    def test_snapshot_and_no_private_ips_or_secrets(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        version_str, snap_path = _resolve_snapshot_path(text)
        self.assertGreaterEqual(
            tuple(int(x) for x in version_str.split(".")),
            (2026, 11, 29, 4),
        )
        self.assertTrue(snap_path.exists(), f"Missing matching archive snapshot {snap_path.name}")
        self.assertEqual(snap_path.read_text(encoding="utf-8"), text)

        forbidden_markers = (
            "95.169.1.190",
            "166.1.247.138",
            "24.249.245.244",
            "43.172.71.245",
            "pxy4free",
            "vless://",
            "4LLD0OQWTX5LPPS1",
        )
        files_to_scan = [CONF_PATH, snap_path] + sorted((ROOT / "clash").glob("*.yaml"))
        for fp in files_to_scan:
            content = fp.read_text(encoding="utf-8")
            for marker in forbidden_markers:
                self.assertNotIn(marker.lower(), content.lower(), f"Forbidden marker {marker} in {fp.name}")

    def test_mail_realtek_direct_precedes_corp_without_widening(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()

        mail_idx = lines.index("DOMAIN,mail.realtek.com,DIRECT")
        corp_idx = lines.index("DOMAIN-SUFFIX,realtek.com,CORP-WINDOWS")
        self.assertLess(mail_idx, corp_idx)

        real_ip = next(line for line in lines if line.startswith("always-real-ip ="))
        real_ip_entries = [item.strip() for item in real_ip.split("=", 1)[1].split(",")]
        skip_proxy = next(line for line in lines if line.startswith("skip-proxy ="))
        skip_proxy_entries = [item.strip() for item in skip_proxy.split("=", 1)[1].split(",")]

        for entries in (real_ip_entries, skip_proxy_entries):
            self.assertIn("mail.realtek.com", entries)
            self.assertNotIn("realtek.com", entries)
            self.assertNotIn("*.realtek.com", entries)

        for ai_domain in ("claude.ai", "claude.com", "anthropic.com", "claudeusercontent.com"):
            self.assertIn(f"DOMAIN-SUFFIX,{ai_domain},PROXY", lines)
            self.assertNotIn(ai_domain, skip_proxy_entries)
            self.assertNotIn(f"*.{ai_domain}", skip_proxy_entries)

        clash_rules = (ROOT / "clash" / "clash_rules.yaml").read_text(encoding="utf-8").splitlines()
        self.assertLess(
            clash_rules.index("  - DOMAIN,mail.realtek.com,DIRECT"),
            clash_rules.index("  - DOMAIN-SUFFIX,realtek.com,CORP-WINDOWS"),
        )

        for name in ("work_merge_template.yaml", "clash_merge_template.yaml"):
            content = (ROOT / "clash" / name).read_text(encoding="utf-8")
            tpl_lines = content.splitlines()
            self.assertLess(
                tpl_lines.index("  - DOMAIN,mail.realtek.com,DIRECT"),
                tpl_lines.index("  - RULE-SET,sr-company,CORP-WINDOWS"),
            )
            self.assertIn('    - "mail.realtek.com"', tpl_lines)

        client_tpl = (ROOT / "clash" / "client_merge_template.yaml").read_text(encoding="utf-8")
        self.assertNotIn("mail.realtek.com", client_tpl)

    def test_home_macmini_routing_and_clash_direct_fallback(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertIn("DOMAIN,mm.smilion.fyi,HOME-MACMINI", lines)
        self.assertNotIn("DOMAIN,mm.smilion.fyi,DIRECT", lines)

        real_ip = next(line for line in lines if line.startswith("always-real-ip ="))
        real_ip_entries = [item.strip() for item in real_ip.split("=", 1)[1].split(",")]
        skip_proxy = next(line for line in lines if line.startswith("skip-proxy ="))
        skip_proxy_entries = [item.strip() for item in skip_proxy.split("=", 1)[1].split(",")]
        self.assertNotIn("mm.smilion.fyi", real_ip_entries)
        self.assertNotIn("mm.smilion.fyi", skip_proxy_entries)

        clash_direct = (ROOT / "clash" / "rules_direct.yaml").read_text(encoding="utf-8").splitlines()
        self.assertIn("  - DOMAIN,mm.smilion.fyi", clash_direct)

    def test_company_host_172_26_75_26_routes_corp_windows_before_lan_direct(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()

        corp_idx = lines.index("IP-CIDR,172.26.75.26/32,CORP-WINDOWS,no-resolve")
        lan_idx = lines.index("IP-CIDR,172.16.0.0/12,DIRECT,no-resolve")
        self.assertLess(corp_idx, lan_idx)

        skip_proxy = next(line for line in lines if line.startswith("skip-proxy ="))
        skip_proxy_entries = [item.strip() for item in skip_proxy.split("=", 1)[1].split(",")]
        bypass_tun = next(line for line in lines if line.startswith("bypass-tun ="))
        bypass_tun_entries = [item.strip() for item in bypass_tun.split("=", 1)[1].split(",")]

        for entries in (skip_proxy_entries, bypass_tun_entries):
            for forbidden in ("172.26.75.26", "172.26.75.26/32", "172.16.0.0/12"):
                self.assertNotIn(forbidden, entries)

        clash_company = (ROOT / "clash" / "rules_company.yaml").read_text(encoding="utf-8").splitlines()
        self.assertIn("  - IP-CIDR,172.26.75.26/32,no-resolve", clash_company)

        clash_rules = (ROOT / "clash" / "clash_rules.yaml").read_text(encoding="utf-8").splitlines()
        self.assertLess(
            clash_rules.index("  - IP-CIDR,172.26.75.26/32,CORP-WINDOWS,no-resolve"),
            clash_rules.index("  - IP-CIDR,172.16.0.0/12,DIRECT,no-resolve"),
        )

        for name in ("rules_direct.yaml", "rules_proxy.yaml"):
            non_comment_lines = [
                line for line in (ROOT / "clash" / name).read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            self.assertNotIn(
                "172.26.75.26",
                "\n".join(non_comment_lines),
                f"172.26.75.26 rule should not appear in {name}",
            )

        client_tpl = (ROOT / "clash" / "client_merge_template.yaml").read_text(encoding="utf-8")
        self.assertNotIn("172.26.75.26", client_tpl)

    def test_meeting_tencent_and_teams_direct_and_geoip_cn_fallback(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()

        real_ip = next(line for line in lines if line.startswith("always-real-ip ="))
        real_ip_entries = [item.strip() for item in real_ip.split("=", 1)[1].split(",")]
        skip_proxy = next(line for line in lines if line.startswith("skip-proxy ="))
        skip_proxy_entries = [item.strip() for item in skip_proxy.split("=", 1)[1].split(",")]
        bypass_tun = next(line for line in lines if line.startswith("bypass-tun ="))
        bypass_tun_entries = [item.strip() for item in bypass_tun.split("=", 1)[1].split(",")]

        for suffix in (
            "qcloud.com",
            "tencent-cloud.net",
            "voovmeeting.com",
            "teams.microsoft.com",
            "teams.cloud.microsoft",
            "skype.com",
        ):
            self.assertIn(f"DOMAIN-SUFFIX,{suffix},DIRECT", lines)
            self.assertIn(suffix, real_ip_entries)
            self.assertIn(suffix, skip_proxy_entries)

        for cidr in ("52.112.0.0/14", "52.120.0.0/14", "13.107.64.0/18"):
            self.assertIn(f"IP-CIDR,{cidr},DIRECT,no-resolve", lines)
            self.assertIn(cidr, skip_proxy_entries)
            self.assertIn(cidr, bypass_tun_entries)

        ru_idx = lines.index("GEOIP,RU,justg-vps-RU-direct")
        cn_idx = lines.index("GEOIP,CN,DIRECT")
        final_idx = lines.index("FINAL,PROXY")
        self.assertLess(ru_idx, cn_idx)
        self.assertLess(cn_idx, final_idx)

        clash_direct = (ROOT / "clash" / "rules_direct.yaml").read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any(line.strip().startswith("- GEOIP,") for line in clash_direct),
            "GEOIP rules must not be emitted into rules_direct.yaml classical payload",
        )

        for ai_domain in ("claude.ai", "claude.com", "anthropic.com", "claudeusercontent.com"):
            self.assertIn(f"DOMAIN-SUFFIX,{ai_domain},PROXY", lines)
            self.assertNotIn(ai_domain, skip_proxy_entries)
            self.assertNotIn(f"*.{ai_domain}", skip_proxy_entries)

    def test_tailscale_cgnat_not_in_bypass_tun(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        lines = text.splitlines()

        skip_proxy = next(line for line in lines if line.startswith("skip-proxy ="))
        skip_proxy_entries = [item.strip() for item in skip_proxy.split("=", 1)[1].split(",")]
        bypass_tun = next(line for line in lines if line.startswith("bypass-tun ="))
        bypass_tun_entries = [item.strip() for item in bypass_tun.split("=", 1)[1].split(",")]

        self.assertNotIn("100.64.0.0/10", bypass_tun_entries)
        self.assertIn("111.231.15.226/32", bypass_tun_entries)

        for entry in ("100.64.0.0/10", "ts.net", "*.ts.net"):
            self.assertIn(entry, skip_proxy_entries)

        self.assertIn("IP-CIDR,100.64.0.0/10,DIRECT,no-resolve", lines)
        self.assertIn("DOMAIN-SUFFIX,rtkbf.com,CORP-WINDOWS", lines)
        self.assertIn("IP-CIDR,172.26.75.18/32,CORP-WINDOWS,no-resolve", lines)

        for ai_domain in ("claude.ai", "claude.com", "anthropic.com", "claudeusercontent.com"):
            self.assertIn(f"DOMAIN-SUFFIX,{ai_domain},PROXY", lines)
            self.assertNotIn(ai_domain, skip_proxy_entries)
            self.assertNotIn(f"*.{ai_domain}", skip_proxy_entries)


if __name__ == "__main__":
    unittest.main()
