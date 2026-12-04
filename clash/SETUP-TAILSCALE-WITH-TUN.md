# Tailscale 与 Clash TUN 共存配置

记录于 2026-11-27，在 macOS + homebrew tailscale + Clash Verge Rev(TUN/fake-ip) 环境实测通过。

## 1. 症状

```
$ tailscale status
# Health check:
#   - You are logged out. The last login error was: fetch control key:
#     Get "https://controlplane.tailscale.com/key?v=148": read tcp
#     172.16.116.112:56259->192.200.0.103:443: read: connection reset by peer
unexpected state: NoState
```

`tailscale netcheck` 同样失败：

```
Failed to fetch a DERP map ... https://controlplane.tailscale.com/derpmap/default: EOF
```

## 2. 诊断路径（换机器时按这个查）

### 2.1 检查 DNS，但不要仅凭 IP 网段判断污染

```bash
dig +short controlplane.tailscale.com     # 本机
# 192.200.0.109 192.200.0.110 192.200.0.111 192.200.0.112
```

`192.200.0.0/24` 是 Tailscale 的合法地址段，并非投毒网段。
2026-11-27 经代理查询 Google、Cloudflare 的加密 DNS，均返回 `192.200.0.x`；
[ARIN 注册信息](https://rdap.arin.net/registry/ip/192.200.0.103)确认该网段归 Tailscale Inc. 所有。
同一 IP 经代理访问时，TLS 证书验证通过，并正常返回控制面公钥。
不同地区、地址族的 DNS 答案可能不同，不能仅凭答案不同认定污染。
当前配置启用 fake-ip 后，本机查询可能返回 `198.18.x.x`，这也不是污染。

### 2.2 确认 Clash 是否在劫持 DNS

```bash
# 启用 fake-ip 时，未被过滤的域名通常返回 198.18.x.x
dig +short www.google.com      # → 198.18.0.130
route -n get 1.1.1.1           # → interface utun5, gateway 198.18.0.1
```

看运行中配置（不是磁盘上的文件，两者会不一致）：

```bash
SOCK=/var/run/clash-verge-service/users/501/verge-mihomo.sock
curl -s --unix-socket "$SOCK" http://localhost/configs   # mode / tun / dns
curl -s --unix-socket "$SOCK" http://localhost/rules     # 关键字 tailscale
```

### 2.3 关键判据：tailscaled 的流量有没有进 TUN

```bash
curl -s --unix-socket "$SOCK" http://localhost/connections \
  | python3 -c "import sys,json;print(len(json.load(sys.stdin)['connections'] or []))"
```

上面的命令仅统计全部连接数量，不能判断 tailscaled 是否经过 TUN。
应检查连接的目标域名/IP、入站类型、规则和出口链，并结合请求时间或抓包。
进程名可能为空，短连接也可能不在快照中；本地源 IP 也不能单独证明是否绕过 TUN。

### 2.4 用同一 IP 对比物理网卡直连和代理

注意：`curl --noproxy '*'` 只是不使用 HTTP 代理，仍可能被 TUN 接管。
本机物理网卡为 `en10`，换机器需先确认网卡名。

```bash
# 物理网卡直连，固定目标 IP，排除 DNS 答案不同的影响
curl -v --noproxy '*' --interface en10 \
  --connect-timeout 4 --max-time 7 \
  --resolve controlplane.tailscale.com:443:192.200.0.103 \
  'https://controlplane.tailscale.com/key?v=148'

# 经 HTTP 代理连接相同 IP，仍使用原域名做 TLS 证书验证
curl -v --noproxy '' --proxy http://127.0.0.1:7890 \
  --connect-timeout 4 --max-time 7 \
  --connect-to controlplane.tailscale.com:443:192.200.0.103:443 \
  'https://controlplane.tailscale.com/key?v=148'
```

2026-11-27 实测：直连 TCP 建连成功，但发送 TLS ClientHello 后被重置；
经代理访问同一 IP，证书验证通过且返回 HTTP 200。
这是直连路径遭到阻断或干扰的证据，不能据此唯一确定是防火墙、运营商还是服务端来源限制。

## 3. 根因

当前证据支持以下结论：

1. **当前网络直连 Tailscale 控制面时，TLS 握手被重置**；同一目标经代理正常。
   现象高度符合网络路径干扰，但尚不能确定阻断来源，不能直接断言整个 Tailscale 被墙。
2. **DNS 污染不是本次已证实的原因**：`192.200.0.x` 是合法的 Tailscale 地址。
3. **不能假设开启 TUN 就一定接管 tailscaled 的所有连接**。
   显式为守护进程设置 HTTP/HTTPS 代理后，日志和实际连接均确认控制面经过 Clash，
   tailscaled 恢复 Running。这是本次已验证有效的修复。

fake-ip 不是决定性修复；仅修改 mihomo 规则，也不能保证未进入 mihomo 的连接走代理。

## 4. 改动清单

### 4.1 Clash Verge 增强脚本

文件：`~/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev/profiles/sSEi6qHcbLNc.js`

```js
// ① 在已有 fake-ip-filter 上追加 ts.net；不会移除已有的控制面排除项
config.dns["fake-ip-filter"] = [...new Set([
  ...(config.dns["fake-ip-filter"] || []),
  "+.ts.net",
])];

// ② CGNAT 网段仍直连防环，控制面/DERP 域名走代理组
const tsProxyName = "自动选择";
const tailscaleRules = [
  "IP-CIDR,100.64.0.0/10,DIRECT,no-resolve",
  "IP-CIDR6,fd7a:115c:a1e0::/48,DIRECT,no-resolve",
  "IP-CIDR,8.156.72.42/32,DIRECT,no-resolve",   // 自建 DERP
  `DOMAIN-SUFFIX,tailscale.com,${tsProxyName}`,
  `DOMAIN-SUFFIX,tailscale.io,${tsProxyName}`,
  "DOMAIN-SUFFIX,ts.net,DIRECT",
  `PROCESS-NAME,tailscaled,${tsProxyName}`,
];
config.rules = tailscaleRules.concat(
  config.rules.filter((rule) => !tailscaleRules.includes(rule)),
);
```

`tun` 段保持排除 Tailscale 自己的路由（防止数据面成环）：

```js
config.tun["route-exclude-address"] = [...new Set([
  ...(config.tun["route-exclude-address"] || []),
  "100.64.0.0/10",
  "fd7a:115c:a1e0::/48",
  "8.156.72.42/32",
])];
```

改完需要让 Verge 重载配置才会重新生成 runtime `config.yaml`。

注意：上述追加操作不会清除原有 `fake-ip-filter`，不能保证控制面域名一定使用 fake-ip。
本次修复的关键是守护进程显式使用 HTTP/HTTPS 代理，而不是强制控制面使用 fake-ip。
自建 DERP 的实际链路是 tailscaled → 本机 Clash HTTP CONNECT → DIRECT → DERP，
经过 Clash 不等于经过机场节点。

### 4.2 给 tailscaled 守护进程加代理（决定性的一步）

文件：`/Library/LaunchDaemons/sh.brew.tailscale.plist`（homebrew 安装的 tailscale）

```xml
<key>EnvironmentVariables</key>
<dict>
  <key>HTTP_PROXY</key><string>http://127.0.0.1:7890</string>
  <key>HTTPS_PROXY</key><string>http://127.0.0.1:7890</string>
</dict>
```

首次添加可使用以下命令（避免手写 XML 出错）。这些 `Add` 命令不支持重复执行；
若键已存在，应先检查现值，再按需使用 `Set`，不要重复添加：

```bash
sudo cp /Library/LaunchDaemons/sh.brew.tailscale.plist ~/tailscale.plist.bak
sudo /usr/libexec/PlistBuddy \
  -c "Add :EnvironmentVariables dict" \
  -c "Add :EnvironmentVariables:HTTP_PROXY string http://127.0.0.1:7890" \
  -c "Add :EnvironmentVariables:HTTPS_PROXY string http://127.0.0.1:7890" \
  /Library/LaunchDaemons/sh.brew.tailscale.plist
sudo plutil -lint /Library/LaunchDaemons/sh.brew.tailscale.plist
```

### 4.3 重启守护进程

```bash
sudo launchctl bootout system/sh.brew.tailscale
sudo launchctl enable system/sh.brew.tailscale        # 服务被禁用时需要；I/O error 5 也可能有其他原因
sudo launchctl bootstrap system /Library/LaunchDaemons/sh.brew.tailscale.plist
```

验证环境变量已注入：

```bash
sudo ps eww -p "$(pgrep -f tailscaled | head -1)" | tr ' ' '\n' | grep -i proxy
# HTTP_PROXY=http://127.0.0.1:7890
# HTTPS_PROXY=http://127.0.0.1:7890
```

> 也可以用 `sudo launchctl kickstart -k system/sh.brew.tailscale`，
> 但 kickstart 不会重新读取 plist 里的 EnvironmentVariables，改 plist 后必须走
> bootout + bootstrap。

## 5. 验证

```bash
tailscale status
# 100.84.190.57  leens-macbook-pro-1  ...  macOS  -

tailscale netcheck
# UDP: true / IPv4: yes / Nearest DERP: derper_self 16.7ms
```

守护进程日志里应能看到走代理的痕迹：

```bash
sudo tail -30 /opt/homebrew/var/log/tailscaled.log
# derphttp: CONNECT dial to 8.156.72.42:43443: 200 Connection established
# Switching ipn state Starting -> Running (WantRunning=true, nm=true)
```

## 6. 回滚

```bash
# 1) Clash 脚本：恢复备份
cd ~/Library/Application\ Support/io.github.clash-verge-rev.clash-verge-rev/profiles
cp sSEi6qHcbLNc.js.bak-YYYYMMDD-HHMMSS sSEi6qHcbLNc.js

# 2) 仅删除本次新增的代理变量，保留其他环境变量
# 如果修改前已有这两个键，应恢复原值，而不是删除
sudo /usr/libexec/PlistBuddy \
  -c "Delete :EnvironmentVariables:HTTP_PROXY" \
  -c "Delete :EnvironmentVariables:HTTPS_PROXY" \
  /Library/LaunchDaemons/sh.brew.tailscale.plist
sudo launchctl bootout system/sh.brew.tailscale
sudo launchctl bootstrap system /Library/LaunchDaemons/sh.brew.tailscale.plist
```

## 7. 备注

- Clash 侧的运行时配置文件（`/Library/Application Support/clash-verge-service/users/501/runtime/config.yaml`）
  是**生成物**，直接改会被 Verge 覆盖。要改一律改 profile / 增强脚本。
- `自动选择` 是机场订阅里的 URLTest 组（74 个节点）。想指定节点就把 `tsProxyName`
  改成具体的节点名，例如 `GPT-Reality`（自建 DMIT VLESS，165ms）。
- 遗留健康警告：`macOS Screen Time seems to be blocking Tailscale`。
  当前连接正常，但这不足以确认警告一定是误报；如仍有访问问题，应检查
  「系统设置 → 屏幕使用时间 → 内容与隐私 → 网页内容」的限制。
- tailscaled 使用本机 `127.0.0.1:7890`（Clash mixed-port）。关闭 TUN 不会自动停掉
  HTTP 代理，但退出 Clash 或端口未就绪会影响控制面及使用该代理的 DERP 连接。
  现有节点直连不等于所有功能都不受影响。
- 当前只验证了本次运行恢复；完整重启后的启动顺序、登录前可用性，以及 Clash
  退出/恢复后的重连行为尚未验证，不能承诺开机即用。
- 代理变量写在 Homebrew 管理的 plist 中；升级或重新生成服务配置后应复核是否仍保留。
