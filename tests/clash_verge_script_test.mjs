import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const scriptPath = path.resolve(__dirname, "..", "src", "cproxy", "data", "verge", "clash-verge-script.js");
const scriptSrc = fs.readFileSync(scriptPath, "utf8");

function loadScript() {
  const ctx = { console, globalThis: {} };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(
    `${scriptSrc}\n;globalThis.__exports = { main, matchRegion, dedupeProxyNames, isAiConflictRule, parseMultiplier };`,
    ctx,
  );
  return ctx.__exports;
}

const { main, matchRegion, dedupeProxyNames, isAiConflictRule, parseMultiplier } = loadScript();

// 1. Region matching parity (IN, UK\d, case-sensitive DE, no English/French false positives)
assert.equal(matchRegion("Node in Netherlands 01"), "OTHER");
assert.equal(matchRegion("Île de France 01"), "FR");
assert.equal(matchRegion("节点UK1"), "GB");
assert.equal(matchRegion("节点UK 02"), "GB");
assert.equal(matchRegion("节点DE01"), "DE");
assert.equal(matchRegion("节点IN01"), "IN");
assert.equal(matchRegion("🇮🇳 印度 01"), "IN");
assert.equal(matchRegion("Australia 01"), "AU");

// 2. Multiplier bounds (0 <= mult <= 100)
assert.equal(parseMultiplier("香港 0X"), 0);
assert.equal(parseMultiplier("香港 1.5X"), 1.5);
assert.equal(parseMultiplier("香港 100X"), 100);
assert.equal(parseMultiplier("香港 101X"), 1.0);

// 3. isAiConflictRule ignores trailing ,no-resolve
assert.equal(isAiConflictRule("DOMAIN-SUFFIX,anthropic.com,PROXY,no-resolve"), true);
assert.equal(isAiConflictRule("DOMAIN-SUFFIX,openai.com,DIRECT,no-resolve"), true);
assert.equal(isAiConflictRule("DOMAIN-SUFFIX,openai.com,AI-MANUAL,no-resolve"), false);
assert.equal(isAiConflictRule("DOMAIN-SUFFIX,anthropic.com,AI-CLAUDE,no-resolve"), false);

// 4. dedupeProxyNames guarantees unique names even on pre-existing suffix collisions
const dupCfg = {
  proxies: [
    { name: "US 01", type: "ss", server: "1.1.1.1", port: 443 },
    { name: "US 01", type: "ss", server: "1.1.1.2", port: 443 },
    { name: "US 01 #2", type: "ss", server: "1.1.1.3", port: 443 },
  ],
  "proxy-groups": [{ name: "Proxy", type: "select", proxies: ["US 01", "US 01", "US 01 #2"] }],
};
dedupeProxyNames(dupCfg);
const uniqueNames = new Set(dupCfg.proxies.map((p) => p.name));
assert.equal(uniqueNames.size, 3);
assert.equal(new Set(dupCfg["proxy-groups"][0].proxies).size, 3);

// 5. proxy-providers-only config (no inline proxies) must NOT mutate dns/tun/ipv6
const providerOnly = {
  ipv6: true,
  "proxy-providers": { main: { type: "http", url: "https://example.com/sub" } },
  proxies: [],
  "proxy-groups": [{ name: "Proxy", type: "select", use: ["main"] }],
  rules: ["MATCH,Proxy"],
};
const providerOut = main(structuredClone(providerOnly));
assert.equal(providerOut.ipv6, true);
assert.equal(providerOut.dns, undefined);

// 6. Full main() pipeline: AI-GEMINI / AI-CLAUDE / AI-MANUAL, GEOIP no-resolve, and PROCESS-NAME precedence
const fullCfg = {
  proxies: [
    { name: "🇭🇰 Hong Kong 01", type: "vless", server: "hk.example.com", port: 443, network: "ws" },
    { name: "🇺🇸 United States 01 | 1X", type: "vless", server: "us.example.com", port: 443, network: "ws" },
    { name: "🇹🇼 Taiwan 01 | 1X", type: "vless", server: "tw.example.com", port: 443, network: "ws" },
    { name: "🇯🇵 Japan 01 | IEPL", type: "vless", server: "jp.example.com", port: 443, network: "tcp" },
    { name: "🇯🇵 Japan 99 | 5X", type: "vless", server: "jp5.example.com", port: 443, network: "tcp" },
    { name: "剩余流量: 99GB", type: "ss", server: "info.example.com", port: 80 },
  ],
  "proxy-groups": [
    { name: "Proxy", type: "select", proxies: ["🇭🇰 Hong Kong 01"] },
    { name: "AutoSlow", type: "url-test", interval: 86400, proxies: ["🇭🇰 Hong Kong 01"] },
    { name: "FallbackSlow", type: "fallback", interval: 7200, proxies: ["🇭🇰 Hong Kong 01"] },
  ],
  rules: [
    "DOMAIN-SUFFIX,anthropic.com,Proxy,no-resolve",
    "DOMAIN-SUFFIX,challenges.cloudflare.com,AI-MANUAL",
    "DOMAIN-SUFFIX,challenges.cloudflare.com,Proxy",
    "GEOIP,CN,DIRECT",
    "MATCH,Proxy",
  ],
};
const out = main(structuredClone(fullCfg));
const groupMap = Object.fromEntries(out["proxy-groups"].map((g) => [g.name, g]));
assert.ok(groupMap["AUTO-BEST"]);
assert.equal(groupMap["AUTO-BEST"].type, "url-test");
assert.equal(groupMap["AUTO-BEST"].interval, 180);
assert.equal(groupMap["AUTO-BEST"].tolerance, 50);
assert.equal(groupMap["AUTO-BEST"].lazy, false);
assert.ok(!groupMap["AUTO-BEST"].proxies.includes("剩余流量: 99GB"));
assert.ok(!groupMap["AUTO-BEST"].proxies.includes("🇯🇵 Japan 99 | 5X"));
assert.ok(groupMap["AUTO-BEST"].proxies.includes("🇯🇵 Japan 01 | IEPL"));
assert.ok(groupMap["AUTO-BEST"].proxies.includes("🇺🇸 United States 01 | 1X"));
assert.equal(groupMap["Proxy"].proxies[0], "AUTO-BEST");
assert.ok(groupMap["AutoSlow"].interval > 0 && groupMap["AutoSlow"].interval < 300);
assert.equal(groupMap["AutoSlow"].tolerance, 50);
assert.ok(groupMap["FallbackSlow"].interval > 0 && groupMap["FallbackSlow"].interval < 300);
assert.ok(groupMap["AI-GEMINI"]);
assert.ok(groupMap["AI-CLAUDE"]);
assert.ok(groupMap["AI-MANUAL"]);
assert.ok(!groupMap["AI-CLAUDE"].proxies.includes("🇭🇰 Hong Kong 01"));
assert.ok(!groupMap["AI-MANUAL"].proxies.includes("剩余流量: 99GB"));

const rules = out.rules;
assert.equal(rules[0], "DOMAIN-SUFFIX,google.com,AI-GEMINI");
assert.ok(!rules.includes("GEOIP,CN,DIRECT"));
assert.ok(rules.includes("GEOSITE,cn,DIRECT"));
assert.ok(rules.includes("GEOIP,CN,DIRECT,no-resolve"));
assert.ok(rules.indexOf("GEOSITE,cn,DIRECT") < rules.indexOf("GEOIP,CN,DIRECT,no-resolve"));
assert.ok(rules.indexOf("GEOIP,CN,DIRECT,no-resolve") < rules.indexOf("MATCH,Proxy"));
assert.ok(!rules.includes("DOMAIN-SUFFIX,anthropic.com,Proxy,no-resolve"));
assert.ok(rules.includes("DOMAIN-SUFFIX,anthropic.com,AI-CLAUDE"));
assert.ok(!rules.includes("DOMAIN-SUFFIX,challenges.cloudflare.com,AI-MANUAL"));
assert.ok(rules.includes("DOMAIN-SUFFIX,challenges.cloudflare.com,Proxy"));
assert.ok(rules.includes("PROCESS-NAME,ChatGPT.exe,AI-MANUAL"));

const idxClaude = rules.indexOf("DOMAIN-SUFFIX,anthropic.com,AI-CLAUDE");
const idxPytorch = rules.indexOf("DOMAIN-SUFFIX,pytorch.org,DIRECT");
const idxLan = rules.indexOf("IP-CIDR,127.0.0.0/8,DIRECT,no-resolve");
const idxAgy = rules.indexOf("PROCESS-NAME,agy,AI-MANUAL");
assert.ok(idxClaude >= 0 && idxPytorch >= 0 && idxLan >= 0 && idxAgy >= 0);
assert.ok(idxClaude < idxAgy, "AI-CLAUDE rules must precede PROCESS-NAME,agy,AI-MANUAL");
assert.ok(idxPytorch < idxAgy, "bulk download DIRECT rules must precede PROCESS-NAME,agy,AI-MANUAL");
assert.ok(idxLan < idxAgy, "LAN/loopback DIRECT rules must precede PROCESS-NAME,agy,AI-MANUAL");

// 7. Fake-IP DNS hardening across CyberGuard, Basic, and Kuromis airport patterns;
//    pre-existing GEOSITE,CN,DIRECT deduplicates to GEOSITE,cn,DIRECT.
const baseProxies = [{ name: "🇺🇸 United States 01 | 1X", type: "vless", server: "us.example.com", port: 443, network: "ws" }];

// 7a. CyberGuard pattern
const domesticDnsCfg = main({
  proxies: structuredClone(baseProxies),
  dns: {
    "enhanced-mode": "fake-ip",
    nameserver: ["https://223.5.5.5/dns-query", "https://120.53.53.53/dns-query"],
    fallback: ["1.1.1.1", "8.8.8.8"],
    "fallback-filter": { geoip: true, "geoip-code": "CN", geosite: ["gfw"] },
    "respect-rules": true,
  },
  rules: ["GEOSITE,CN,DIRECT", "GEOIP,CN,DIRECT", "MATCH,Proxy"],
});
assert.equal(domesticDnsCfg.dns.fallback, undefined);
assert.equal(domesticDnsCfg.dns["fallback-filter"], undefined);
assert.equal(domesticDnsCfg.dns["respect-rules"], false);
assert.equal(domesticDnsCfg.rules.filter((r) => /^GEOSITE,\s*cn,\s*DIRECT/i.test(r)).length, 1);
assert.ok(domesticDnsCfg.rules.includes("GEOSITE,cn,DIRECT"));
assert.ok(!domesticDnsCfg.rules.includes("GEOSITE,CN,DIRECT"));

// 7b. Basic-904699 pattern (mixed 8.8.8.8 in nameserver + foreign DoH fallback)
const basicDnsCfg = main({
  proxies: structuredClone(baseProxies),
  dns: {
    "enhanced-mode": "fake-ip",
    nameserver: ["https://doh.pub/dns-query", "https://dns.alidns.com/dns-query", "8.8.8.8"],
    fallback: ["https://1.1.1.1/dns-query", "https://8.8.8.8/dns-query"],
    "respect-rules": true,
  },
  rules: ["MATCH,Proxy"],
});
assert.deepEqual([...basicDnsCfg.dns.nameserver], ["https://doh.pub/dns-query", "https://dns.alidns.com/dns-query"]);
assert.deepEqual([...basicDnsCfg.dns["default-nameserver"]], ["119.29.29.29", "223.5.5.5"]);
assert.equal(basicDnsCfg.dns.fallback, undefined);
assert.equal(basicDnsCfg.dns["respect-rules"], false);

// 7c. Kuromis pattern (ipv6: true, self-loop proxy-server-nameserver, private airport DoH, IPv6 DNS literal)
const kuromisDnsCfg = main({
  ipv6: true,
  proxies: structuredClone(baseProxies),
  dns: {
    ipv6: true,
    "enhanced-mode": "fake-ip",
    "default-nameserver": ["119.29.29.29", "2402:4e00::"],
    "proxy-server-nameserver": ["udp://127.0.0.1:7874"],
    "direct-nameserver": ["system", "119.29.29.29", "2402:4e00::"],
    nameserver: ["https://private-airport.example:44443/dns-query/fake-token"],
  },
  rules: ["MATCH,Proxy"],
});
assert.equal(kuromisDnsCfg.ipv6, false);
assert.equal(kuromisDnsCfg.dns.ipv6, false);
assert.deepEqual([...kuromisDnsCfg.dns["default-nameserver"]], ["119.29.29.29"]);
assert.deepEqual([...kuromisDnsCfg.dns["proxy-server-nameserver"]], ["223.5.5.5", "119.29.29.29"]);
assert.deepEqual([...kuromisDnsCfg.dns["direct-nameserver"]], ["system", "119.29.29.29"]);
assert.deepEqual([...kuromisDnsCfg.dns.nameserver], ["https://223.5.5.5/dns-query", "https://120.53.53.53/dns-query"]);

// 8. Defect 1: bare region code prefer must NOT pull unpinned IEPL ahead of non-IEPL; exact pin DOES go first.
function loadWithGeminiPrefer(preferList) {
  const patched = scriptSrc.replace(
    "const AI_GEMINI_PREFER = [];",
    `const AI_GEMINI_PREFER = ${JSON.stringify(preferList)};`,
  );
  const ctx = { console, globalThis: {} };
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(`${patched}\n;globalThis.__main = main;`, ctx);
  return ctx.__main;
}
const ieplTestProxies = [
  { name: "🇹🇼台湾 02 | IEPL CM", type: "vless", server: "tw.example.com", port: 443 },
  { name: "🇧🇷巴西 01", type: "vless", server: "br.example.com", port: 443 },
];
const regionPreferOut = loadWithGeminiPrefer(["TW", "BR"])({ proxies: structuredClone(ieplTestProxies), rules: ["MATCH,Proxy"] });
assert.equal(regionPreferOut["proxy-groups"].find((g) => g.name === "AI-GEMINI").proxies[0], "🇧🇷巴西 01");
const exactPinOut = loadWithGeminiPrefer(["🇹🇼台湾 02 | IEPL CM", "TW", "BR"])({
  proxies: structuredClone(ieplTestProxies),
  rules: ["MATCH,Proxy"],
});
assert.equal(exactPinOut["proxy-groups"].find((g) => g.name === "AI-GEMINI").proxies[0], "🇹🇼台湾 02 | IEPL CM");

// 9. Defect 2 & 3: GEOIP/IP RULE-SET no-resolve, OpenAI/Claude RULE-SET alignment, pure-IP default-nameserver.
const normOut = main({
  proxies: structuredClone(baseProxies),
  dns: {
    "enhanced-mode": "fake-ip",
    "default-nameserver": ["https://doh.pub/dns-query", "2402:4e00::"],
    nameserver: ["https://223.5.5.5/dns-query"],
  },
  "rule-providers": {
    "Custom-Geo": { type: "http", behavior: "ipcidr" },
    "OpenAI-Site": { type: "http", behavior: "domain" },
    "OpenAI-IP": { type: "http", behavior: "ipcidr" },
    Claude: { type: "http", behavior: "classical" },
  },
  rules: [
    "GEOIP,LAN,DIRECT",
    "RULE-SET,Telegram-IP,Telegram",
    "RULE-SET,Custom-Geo,Proxy",
    "RULE-SET,OpenAI-Site,OpenAI",
    "RULE-SET,OpenAI-IP,OpenAI",
    "RULE-SET,Claude,Claude",
    "MATCH,Proxy",
  ],
});
assert.deepEqual([...normOut.dns["default-nameserver"]], ["119.29.29.29", "223.5.5.5"]);
assert.ok(normOut.rules.includes("GEOIP,LAN,DIRECT,no-resolve"));
assert.ok(normOut.rules.includes("RULE-SET,Telegram-IP,Telegram,no-resolve"));
assert.ok(normOut.rules.includes("RULE-SET,Custom-Geo,Proxy,no-resolve"));
assert.ok(normOut.rules.includes("RULE-SET,OpenAI-Site,AI-MANUAL"));
assert.ok(normOut.rules.includes("RULE-SET,OpenAI-IP,AI-MANUAL,no-resolve"));
assert.ok(normOut.rules.includes("RULE-SET,Claude,AI-CLAUDE"));

// DNS 加固回归：拒绝 #PROXY、伪路径 //alidns.com，清理 nameserver-policy，尊重 whitelist，注入 OpenAI hosts，面板节点归 OTHER
const hardenedOut = main({
  proxies: [
    { name: "剩余流量：100GB 美国", type: "vless", server: "info.example.com", port: 443 },
    { name: "🇺🇸US-1X", type: "vless", server: "us.example.com", port: 443 },
    { name: "🇸🇬SG-1X", type: "ss", server: "sg.example.com", port: 443, cipher: "aes-128-gcm", password: "x" },
  ],
  "proxy-groups": [{ name: "PROXY", type: "select", proxies: ["🇺🇸US-1X", "🇸🇬SG-1X"] }],
  dns: {
    "enhanced-mode": "fake-ip",
    "fake-ip-filter-mode": "whitelist",
    "fake-ip-filter": ["+.example.com"],
    nameserver: [
      "https://223.5.5.5/dns-query#PROXY",
      "https://evil.com//alidns.com/dns-query",
      "https://doh.pub/dns-query",
    ],
    "direct-nameserver": ["https://1.1.1.1/dns-query", "https://223.5.5.5/dns-query"],
    "nameserver-policy": {
      "+.bad.example": "https://1.1.1.1/dns-query",
      "+.cn": "https://223.5.5.5/dns-query",
    },
  },
  rules: ["GEOIP,cn,DIRECT", "GEOIP,CN,DIRECT,no-resolve", "MATCH,PROXY"],
});
assert.deepEqual([...hardenedOut.dns.nameserver], ["https://doh.pub/dns-query"]);
assert.deepEqual([...hardenedOut.dns["direct-nameserver"]], ["https://223.5.5.5/dns-query"]);
assert.deepEqual({ ...hardenedOut.dns["nameserver-policy"] }, { "+.cn": "https://223.5.5.5/dns-query" });
assert.deepEqual([...hardenedOut.dns["fake-ip-filter"]], ["+.example.com"]);
assert.equal(hardenedOut.hosts["chatgpt.com"], "172.64.155.209");
assert.equal(hardenedOut.dns["use-hosts"], true);
assert.equal(hardenedOut.proxies.find(p => p.name === "🇺🇸US-1X")["ip-version"], "ipv4");
assert.equal(hardenedOut.rules.filter(r => /^GEOIP,cn,DIRECT/i.test(r)).length, 1);
assert.ok(hardenedOut.rules.some(r => r.includes("PROCESS-NAME,google-chrome") && r.includes("AI-MANUAL-KEEPALIVE")));

console.log("clash_verge_script_test.mjs: PASS");
