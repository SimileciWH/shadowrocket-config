# 路由安全规则

## Claude/Anthropic 硬边界

每次修改前后都检查：

```bash
rg -n 'claude|anthropic|skip-proxy|always-real-ip' sr_ai_secure_final.conf
```

必须保持：

- `claude.ai`、`claude.com`、`anthropic.com`、`claudeusercontent.com` 强制 `PROXY`。
- 不把 Claude/Anthropic 域名加入 `skip-proxy`。
- 不新增会吞掉 Claude/Anthropic 的宽泛 `DIRECT` 规则、云厂商后缀或 IP 段。
- 除非用户明确要求“调整 Claude 路由”，否则 Claude 相关规则只验证，不顺手改。

## DIRECT 三层规则

当证据支持某域名直连时，优先加三层最小规则：

```ini
always-real-ip = ...,example.com,*.example.com,...
skip-proxy = ...,example.com,*.example.com,...

# Example direct
DOMAIN-SUFFIX,example.com,DIRECT
```

适用：国内站、CloudKit/iCloud、某些 CDN/EdgeOne 域名在代理或 fake-IP 路径超时，但真实直连可用。

## PROXY 规则

当证据支持代理路径更稳定时：

```ini
DOMAIN-SUFFIX,example.com,PROXY
```

同时确认该域名没有被误放进 `skip-proxy`。是否加入 `always-real-ip` 要有证据，不默认添加。

## 收敛原则

- 先加失败主域名，不加页面所有外链。
- 优先域名规则，不写死临时 IP。
- 不为了一个 URL 扩大到整个云厂商或整个 IP 段。
- AI 敏感域名、IP 检测站、国内直连站分区摆放，避免后续误读。

## Reboot 自动恢复红线

- 凡涉及网络设定、代理/分流、隧道或依赖网络环境的应用配置，默认必须确保对应电脑 reboot 后可自动恢复，除非用户当轮明确说明无需保证 reboot 恢复。
- 落地时必须核验四项：1) 配置与凭据已持久化落盘；2) 系统登录/自启项（LaunchAgent/Login Item/System Extension）已就绪；3) 启动脚本对上游代理端口做就绪等待并注入完整代理环境变量；4) 通过真实重启或 `launchctl kickstart` 验证冷启动恢复结果。

## Shadowrocket [Proxy Group] 非嵌套与 UI 入口规则（2026-11-29 实机纠偏）

- **禁止在 Shadowrocket 中做策略组嵌套**：iOS Shadowrocket 对 `[Proxy Group]` 内 `select` 嵌套 `fallback` / `url-test` 子策略组兼容受限；实机验证（2026-11-29 `IMG_7165`）当写成 `PROXY = select,AUTO-CA-RESI,policy-regex-filter=.*` 时，`policy-regex-filter=.*` 会只抓取全局原始服务器节点并丢弃子策略组 `AUTO-CA-RESI`，导致 `PROXY` 退化为静态手动组而无法自动故障转移。若需让所有 `PROXY` 规则自动故障转移，**必须直接将 `PROXY` 定义为扁平 `fallback`（不套娃）**，例如：
  ```ini
  [Proxy Group]
  PROXY = fallback,url=http://www.gstatic.com/generate_204,interval=180,timeout=5,policy-regex-filter=(?i)(BWG.*CALIFORNIA|DediOne.*CA-Resi)
  ```
- **准确区分 iOS Shadowrocket UI 入口与开关建议**：
  - 策略组（`[Proxy Group]`）不在 **首页 → 全局路由**（这里仅切换 `配置 / 代理 / 直连 / 场景` 与本地文件夹），而在 **首页「本地节点」右上方「分叉路标」图标** 或 **底部「配置」→ 当前配置文件 `ⓘ` → 代理分组**；给用户指引时必须写明准确入口，不可把两者混为一谈。
  - 若要让 `fallback` 策略组严格按列表顺序稳定运行，须提示保持 **全局路由选「配置」**，且关闭 **「全局路由 → 启用回退」** 以及分组内部的 **「根据 Ping 排序」** 和 **「测试并选择最快的服务器」**（否则会被延迟排序打乱主备优先级或随机切往直出节点）。

## 国内云中转 `:443` Reality SNI 选型与 `HOME-MACMINI` 维护边界（2026-11-29 抓包实证）

- **严禁在国内云 `:443` 端口选用未备案境外域名作 SNI**：在国内云（如腾讯云上海）公网 `:443` 上承载 HAProxy / VLESS Reality 入站时，严禁选用未完成国内 ICP 备案的境外域名（例如 `www.icloud.com`），否则会触发机房边缘旁路 DPI 注入伪造 `TCP RST`（约 94% 握手在 ClientHello 后即以 `0 CD / 0 CR` 秒断，仅偶发钻过极窄时间窗）。
- **合规 SNI 选型与上线前门禁**：国内云 `:443` Reality 入站必须选用**已完成国内 ICP 备案且支持 `TLS 1.3 + X25519 + h2`** 的域名（如 `www.apple.com.cn`），且同端口各路分流 SNI 互不冲突；凡新增或变更 `:443` SNI 路由，上线前必须从外部公网跨地域连续实测至少 `20` 次独立新连接，并核验服务端日志零 `0 CD / 0 CR` 异常重置。
- **仓库与节点职责边界**：本仓库 `sr_ai_secure_final.conf` 仅维护客户端分流规则（如 `DOMAIN,mm.smilion.fyi,HOME-MACMINI`），绝不保存具体节点链接、UUID、密钥或私有回流配置；当仅更换节点侧 Reality SNI 时无需改动分流规则文件，但须在私有客户端配置中同步更新节点并确认 `HOME-MACMINI` 分流生效（Clash 端继续保持 `mm.smilion.fyi` 走直连规则集，不引入 Shadowrocket 专属节点名）。
