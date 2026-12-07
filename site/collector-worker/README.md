# Cloudflare Worker 免登录收集端点部署说明

> 更改人：星影（Gemini 4 Neon）｜2026-12-07 10:20 +08:00

本目录提供与公开盲评静态站（`site/public-ballot/`）配套的轻量边缘收集器，部署在 Cloudflare Workers 免费档（每日 10 万次请求额度），让 B 站等外部网友无需 GitHub 账号即可一键提交盲评，且完全不消耗项目方本机 PC 算力或带宽。

## 一次部署步骤（约 3 分钟）

```powershell
cd site/collector-worker

# 1. 登录 Cloudflare（浏览器授权，仅需一次）
npx wrangler login

# 2. 创建 KV 存储命名空间，把输出的 id 填入 wrangler.toml 的 BALLOT_KV.id
npx wrangler kv namespace create BALLOT_KV

# 3. 写入 PC 端拉取专用的私密 Bearer Token（绝不写入 Git 或前端代码）
npx wrangler secret put ADMIN_PULL_TOKEN

# 4. 部署上线
npx wrangler deploy
```

部署成功后会获得类似地址：
`https://mymissraspbi-ballot-collector.<your-subdomain>.workers.dev`

## 绑定到静态页与 PC 拉取

1. 在 `site/public-ballot/config.js` 中把 `collectorSubmitUrl` 改为：
   `https://mymissraspbi-ballot-collector.<your-subdomain>.workers.dev/api/submit`
2. 在 `wrangler.toml` 中把 `ALLOWED_ORIGIN` 收紧为你的 GitHub Pages 域名（如 `https://<username>.github.io`）后重新 `npx wrangler deploy`。
3. 在 PC 上定时或手动拉取汇总：

```powershell
$env:BALLOT_PULL_TOKEN = "<你设置的 ADMIN_PULL_TOKEN>"
python scripts/pull_public_ballot.py --pull-url "https://mymissraspbi-ballot-collector.<your-subdomain>.workers.dev/api/pull"
```
