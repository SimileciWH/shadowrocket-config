#!/usr/bin/env python3
"""Unit tests for zero-DNS-leak SSOT upgrades and compile_singbox_profiles.py."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CONF_PATH = ROOT / "sr_ai_secure_final.conf"

spec_csp = importlib.util.spec_from_file_location(
    "compile_singbox_profiles", ROOT / "scripts" / "compile_singbox_profiles.py"
)
csp = importlib.util.module_from_spec(spec_csp)
spec_csp.loader.exec_module(csp)

spec_par = importlib.util.spec_from_file_location(
    "check_singbox_parity", ROOT / "scripts" / "check_singbox_parity.py"
)
parity = importlib.util.module_from_spec(spec_par)
spec_par.loader.exec_module(parity)


def _sample_base_config(include_corp_socks: bool = True) -> dict:
    outbounds = [
        {"type": "direct", "tag": "direct"},
        {"type": "socks", "tag": "proxy-primary", "server": "127.0.0.1", "server_port": 1080},
        {"type": "selector", "tag": "proxy", "outbounds": ["proxy-primary"]},
    ]
    if include_corp_socks:
        outbounds.append({"type": "socks", "tag": "corp-socks", "server": "127.0.0.1", "server_port": 1088})
    return {
        "log": {"level": "info", "timestamp": True},
        "inbounds": [
            {"type": "mixed", "tag": "mixed-in", "listen": "127.0.0.1", "listen_port": 17845},
            {"type": "mixed", "tag": "probe-primary", "listen": "127.0.0.1", "listen_port": 17851},
        ],
        "outbounds": outbounds,
        "route": {
            "rules": [
                {"inbound": ["probe-primary"], "outbound": "proxy-primary"},
            ],
            "final": "proxy",
        },
        "experimental": {"clash_api": {"external_controller": "127.0.0.1:19090"}},
    }


class ZeroDnsLeakSsotAndCompilerTests(unittest.TestCase):
    def test_ssot_removes_google_real_ip_and_protects_proxy_before_cn_direct(self):
        text = CONF_PATH.read_text(encoding="utf-8")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

        real_line = next(ln for ln in lines if ln.startswith("always-real-ip ="))
        real_items = {x.strip().lower() for x in real_line.split("=", 1)[1].split(",") if x.strip()}
        skip_line = next(ln for ln in lines if ln.startswith("skip-proxy ="))
        skip_items = {x.strip().lower() for x in skip_line.split("=", 1)[1].split(",") if x.strip()}

        for forbidden_google in (
            "oauth2.googleapis.com",
            "accounts.google.com",
            "codeassist.google.com",
            "*.googleapis.com",
            "google.com",
            "*.google.com",
            "antigravity.google",
            "t3.codes",
            "t3coderelay.com",
        ):
            self.assertNotIn(forbidden_google, real_items)
            self.assertNotIn(forbidden_google, skip_items)

        self.assertIn("*.cn", skip_items)
        self.assertIn("DOMAIN-SUFFIX,cn,DIRECT", lines)
        self.assertIn("DOMAIN-SUFFIX,jd.com,DIRECT", lines)
        self.assertIn("DOMAIN,frontier-im.douyin.com.bytedns1.com,DIRECT", lines)
        self.assertIn("DOMAIN,imap.mail.me.com,DIRECT", lines)

        cn_direct_idx = lines.index("DOMAIN-SUFFIX,cn,DIRECT")
        geoip_cn_idx = lines.index("GEOIP,CN,DIRECT")
        for sfx in (
            "google.com",
            "googleapis.com",
            "gstatic.com",
            "googleusercontent.com",
            "googletagmanager.com",
            "antigravity.google",
            "t3.codes",
            "t3coderelay.com",
            "ip111.cn",
        ):
            rule = f"DOMAIN-SUFFIX,{sfx},PROXY"
            self.assertIn(rule, lines)
            idx = lines.index(rule)
            self.assertLess(idx, cn_direct_idx)
            self.assertLess(idx, geoip_cn_idx)

    def test_home_profile_zero_dns_leak_and_route_order(self):
        base = _sample_base_config(include_corp_socks=True)
        cfg = csp.compile_singbox_config(base, CONF_PATH, profile="home", rulesets_dir="/tmp/rulesets")

        dns = cfg["dns"]
        self.assertEqual(dns["final"], "doh-proxy")
        self.assertEqual(dns["strategy"], "ipv4_only")
        self.assertIs(dns["independent_cache"], True)
        self.assertEqual([s["tag"] for s in dns["servers"]], ["local-dns", "doh-proxy"])
        self.assertEqual(cfg["route"]["default_domain_resolver"], "local-dns")

        # Parity check must pass 100%
        p_res = parity.check_parity(CONF_PATH, cfg, check_corp=True)
        self.assertEqual(p_res["missing"], {"DIRECT": [], "PROXY": [], "CORP-WINDOWS": []})
        self.assertEqual(p_res["missing_vps_ips"], [])
        self.assertTrue(p_res["dns_order_ok"])

        rules = cfg["route"]["rules"]
        self.assertEqual(rules[0], {"action": "sniff"})
        self.assertEqual(rules[1], {"inbound": ["probe-primary"], "action": "route", "outbound": "proxy-primary"})
        self.assertEqual(rules[2]["action"], "reject")
        self.assertIn("metadata.google.internal", rules[2]["domain"])
        self.assertIn("staging.to-do.microsoft.com", rules[2]["domain"])

        # mail.realtek.com direct precedes corp-socks suffix & ip_is_private
        mail_idx = next(i for i, r in enumerate(rules) if "mail.realtek.com" in (r.get("domain") or []))
        corp_sfx_idx = next(i for i, r in enumerate(rules) if r.get("outbound") == "corp-socks" and "domain_suffix" in r)
        corp_ip_idx = next(i for i, r in enumerate(rules) if r.get("outbound") == "corp-socks" and "ip_cidr" in r)
        priv_idx = next(i for i, r in enumerate(rules) if r.get("ip_is_private") is True)
        self.assertEqual(rules[mail_idx]["outbound"], "direct")
        self.assertLess(mail_idx, corp_sfx_idx)
        self.assertLess(corp_ip_idx, priv_idx)

        # PROXY UDP reject precedes PROXY route, which precedes .cn direct
        proxy_udp_idx = next(
            i for i, r in enumerate(rules)
            if "google.com" in (r.get("domain_suffix") or []) and r.get("network") == "udp"
        )
        proxy_route_idx = next(
            i for i, r in enumerate(rules)
            if "google.com" in (r.get("domain_suffix") or []) and r.get("outbound") == "proxy"
        )
        cn_route_idx = next(
            i for i, r in enumerate(rules)
            if "cn" in (r.get("domain_suffix") or []) and r.get("outbound") == "direct"
        )
        self.assertEqual(rules[proxy_udp_idx]["action"], "reject")
        self.assertLess(proxy_udp_idx, proxy_route_idx)
        self.assertLess(proxy_route_idx, cn_route_idx)

        # Tail guards: doh-proxy resolve -> geoip-cn -> udp reject -> ::/0 reject
        self.assertEqual(rules[-4], {"action": "resolve", "server": "doh-proxy", "strategy": "ipv4_only"})
        self.assertEqual(rules[-3], {"rule_set": ["geoip-cn"], "action": "route", "outbound": "direct"})
        self.assertEqual(rules[-2], {"network": "udp", "action": "reject"})
        self.assertEqual(rules[-1], {"ip_cidr": ["::/0"], "action": "reject"})
        self.assertEqual(cfg["route"]["final"], "proxy")

    def test_corp_profile_uses_corp_dns_and_cn_doh_and_windows_ruleset_paths(self):
        base = _sample_base_config(include_corp_socks=False)
        cfg = csp.compile_singbox_config(
            base,
            CONF_PATH,
            profile="corp",
            rulesets_dir=r"C:\Users\admin\sing-box\rulesets",
            sb_version="1.13",
        )
        dns = cfg["dns"]
        self.assertEqual([s["tag"] for s in dns["servers"]], ["corp-dns", "cn-doh", "doh-proxy"])
        self.assertEqual(dns["final"], "doh-proxy")
        self.assertEqual(cfg["route"]["default_domain_resolver"], "cn-doh")
        self.assertEqual(
            cfg["route"]["rule_set"][0]["path"],
            r"C:\Users\admin\sing-box\rulesets\geosite-cn.srs",
        )

        # First DNS rules resolve corporate domains via corp-dns; ip111.cn resolves via doh-proxy before cn -> cn-doh
        corp_dns_idx = next(
            i for i, r in enumerate(dns["rules"])
            if "realtek.com" in (r.get("domain_suffix") or []) and r.get("server") == "corp-dns"
        )
        proxy_dns_idx = next(
            i for i, r in enumerate(dns["rules"])
            if "ip111.cn" in (r.get("domain_suffix") or []) and r.get("server") == "doh-proxy"
        )
        cn_dns_idx = next(
            i for i, r in enumerate(dns["rules"])
            if "cn" in (r.get("domain_suffix") or []) and r.get("server") == "cn-doh"
        )
        self.assertLess(corp_dns_idx, proxy_dns_idx)
        self.assertLess(proxy_dns_idx, cn_dns_idx)

        # In corp mode all corporate suffixes & CIDRs route to direct (after corp-dns resolve)
        rules = cfg["route"]["rules"]
        self.assertTrue(
            any(
                "realtek.com" in (r.get("domain_suffix") or [])
                and r.get("action") == "resolve"
                and r.get("server") == "corp-dns"
                for r in rules
            )
        )
        self.assertTrue(
            any(
                "realtek.com" in (r.get("domain_suffix") or [])
                and r.get("outbound") == "direct"
                for r in rules
            )
        )

    def test_cli_atomic_0600_output_and_real_singbox_check(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            in_p = tdir / "base.json"
            out_p = tdir / "compiled.json"
            in_p.write_text(json.dumps(_sample_base_config(include_corp_socks=True)), encoding="utf-8")

            rc = csp.main([
                "--sr-conf", str(CONF_PATH),
                "--base-config", str(in_p),
                "--output", str(out_p),
                "--profile", "home",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(out_p.exists())
            if os.name != "nt":
                self.assertEqual(out_p.stat().st_mode & 0o777, 0o600)

            sb_bin = shutil.which("sing-box") or "/opt/homebrew/bin/sing-box"
            if Path(sb_bin).is_file():
                chk = subprocess.run([sb_bin, "check", "-c", str(out_p)], capture_output=True, text=True)
                self.assertEqual(chk.returncode, 0, chk.stderr)


if __name__ == "__main__":
    unittest.main()
