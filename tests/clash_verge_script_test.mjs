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
    { name: "剩余流量: 99GB", type: "ss", server: "info.example.com", port: 80 },
  ],
  "proxy-groups": [{ name: "Proxy", type: "select", proxies: ["🇭🇰 Hong Kong 01"] }],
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

// 7. Fake-IP domestic DNS strips fallback/fallback-filter & disables respect-rules;
//    foreign DNS preserves them; pre-existing GEOSITE,CN,DIRECT deduplicates to GEOSITE,cn,DIRECT.
const baseProxies = [{ name: "🇺🇸 United States 01 | 1X", type: "vless", server: "us.example.com", port: 443, network: "ws" }];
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

const foreignDnsCfg = main({
  proxies: structuredClone(baseProxies),
  dns: {
    "enhanced-mode": "fake-ip",
    nameserver: ["8.8.8.8", "https://doh.pub/dns-query"],
    fallback: ["1.1.1.1"],
    "respect-rules": true,
  },
  rules: ["MATCH,Proxy"],
});
assert.deepEqual(foreignDnsCfg.dns.fallback, ["1.1.1.1"]);
assert.equal(foreignDnsCfg.dns["respect-rules"], true);

console.log("clash_verge_script_test.mjs: PASS");
